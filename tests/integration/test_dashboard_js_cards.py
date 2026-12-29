"""Dashboard card, timeline, and branch-routing behaviors exercised with a real Node.js runtime."""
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

from test_dashboard_js import PRELUDE, STORY_STUBS, S, _functions, _run_node, _vars, _question_task


def _card_task():
    """An open human item with a form of the four field types, and an agent's comment (a REPLY record the
    runner wrote) proposing a conclusion."""
    recs = [
        {"id": "t1.1", "seq": 1, "timestamp": 1010.0, "kind": "msg", "action": "ITEM", "author": "claude-planner",
         "key": "q", "title": "Which port?", "role": "human"},
        {"id": "t1.2", "seq": 2, "timestamp": 1020.0, "kind": "msg", "action": "HUMAN_REPLY", "author": "Chuan",
         "item": "q", "summary": S("Why 8080?"), "open": True},
        {"id": "t1#3", "seq": 3, "timestamp": 1030.0, "kind": "event", "action": "AGENT_STARTED", "item": "q",
         "role": "planner", "author": "claude-planner", "work": {"kind": "comment", "reply": "t1.2"}},
        {"id": "t1.4", "seq": 4, "timestamp": 1040.0, "kind": "msg", "action": "HUMAN_REPLY", "author": "claude-planner",
         "item": "q", "summary": S("Because 80 needs root."), "open": True, "agent": True, "mode": "comment",
         "started": "t1#3", "resolution": "Use 8080."},
        {"id": "t1#5", "seq": 5, "timestamp": 1041.0, "kind": "event", "action": "AGENT_FINISHED", "started": "t1#3",
         "outcome": "ok", "data": {"result": "Because 80 needs root. <resolution>IGNORED</resolution>", "subtype": "success"}},
    ]
    fields = [
        {"name": "proto", "type": "choice", "label": "Protocol", "options": ["tcp", "udp"], "recommended": "tcp", "fill": "input"},
        {"name": "port", "type": "number", "label": "Port", "fill": "input", "required": True},
        {"name": "doc", "type": "ref", "label": "Where it is written", "kind": "file", "fill": "input"},
    ]
    item = {"key": "q", "title": "Which port?", "role": "human", "state": "waiting", "stored": "open",
            "waits_for": "answer", "after": [], "ask": None, "resolved": None, "attempts": 0, "turns": 0, "cost_usd": 0.0,
            "parent": None, "next": "done", "yields": 0, "form": {"fields": fields, "values": {}}}
    return {"id": "t1", "run": "running", "files": [], "events": [r for r in recs if r["kind"] == "event"],
            "turns": [{"entries": [r for r in recs if r["kind"] == "msg"]}], "items": [item]}


def test_an_agents_comment_record_is_the_comment_and_carries_the_proposal_not_the_run_result():
    res = _run_node(f"""
const t = {json.dumps(_card_task())};
const th = itemThread(t, 'q');
console.log(JSON.stringify({{ kinds: th.blocks.map(b => b.kind), c: th.comments.map(c => [c.text, c.resolution, c.ok]),
  proposal: th.proposal, count: threadCounts(t).q.count, replies: th.replies.length }}));
""")
    assert res["kinds"] == ["reply", "comment"]            # the agent's REPLY is not drawn as a person's reply
    assert res["c"] == [["Because 80 needs root.", "Use 8080.", True]]
    assert res["proposal"] == "Use 8080." and res["replies"] == 1 and res["count"] == 2


def test_the_form_card_model_prefills_validates_and_builds_the_submit_body():
    res = _run_node(f"""
const t = {json.dumps(_card_task())};
const it = itemByKey(t, 'q'), th = itemThread(t, 'q');
const m = cardModel(it, th.proposal, {{}});
const names = m.fields.map(f => f.name);
const body0 = submitBody(m);
const m2 = cardModel(it, th.proposal, {{ port: '8080', summary: 'Mine', doc: 'a.md' }});
const m3 = cardModel(it, '', {{ port: '8080' }});
const bad = cardModel(it, th.proposal, {{ port: 'x' }});
console.log(JSON.stringify({{ names, summary: m.summary, proto: m.fields[0].value, valid: m.valid, goal: m.goal,
  body0, body: submitBody(m2), generated: submitBody(m3), badErr: bad.fields.find(f => f.name === 'port').error, card: hasCard(it),
  legacy: hasCard({{ role: 'human', state: 'waiting' }}), composer: composerModel(t, it, th).buttons.map(b => b.act) }}));
""")
    assert res["names"] == ["proto", "port", "doc"]            # the summary is the note box, not a field
    assert res["summary"] == {"value": "Use 8080.", "editable": True, "prefilled": True, "required": False}
    assert (res["proto"], res["valid"], res["goal"]) == ("tcp", False, "Which port?")
    assert res["body0"] is None                                   # port is required
    assert res["body"] == {"form": {"proto": "tcp", "port": 8080, "doc": "a.md"}, "summary": "Mine"}
    assert res["generated"] == {"form": {"proto": "tcp", "port": 8080}, "summary": "proto: tcp"}
    assert res["badErr"] == "A number" and res["card"] and not res["legacy"]
    assert "resolve" not in res["composer"] and "reject" not in res["composer"]   # the card submits


def test_a_card_without_fields_needs_the_note_and_an_approval_note_may_stay_empty():
    res = _run_node("""
const ask = { role: 'human', title: 'Why?', goal: 'Why?', key: 'q', state: 'waiting', stored: 'open', form: { fields: [], values: {} } };
const none = cardModel(ask, '', {});
const typed = cardModel(ask, '', { summary: ' Because. ' });
const prop = cardModel(ask, 'Agent says.', {});
const appr = { ...ask, form: { fields: [{ name: 'approved', type: 'choice', options: ['yes', 'no'], required: true, fill: 'person' }], values: {} } };
const a0 = cardModel(appr, '', {}), a1 = cardModel(appr, '', { approved: 'yes' });
console.log(JSON.stringify({ card: hasCard(ask), noneValid: none.valid, noneBody: submitBody(none), req: none.summary.required,
  typed: submitBody(typed), prop: [prop.summary.value, prop.summary.prefilled, submitBody(prop)],
  a0: [a0.valid, a0.summary.required], a1: submitBody(a1) }));
""")
    assert res["card"] and res["req"] and not res["noneValid"] and res["noneBody"] is None
    assert res["typed"] == {"form": {}, "summary": "Because."}
    assert res["prop"] == ["Agent says.", True, {"form": {}, "summary": "Agent says."}]
    assert res["a0"] == [False, False]
    assert res["a1"] == {"form": {"approved": "yes"}, "summary": "approved: yes"}


def test_the_compact_timeline_nests_items_under_their_container():
    res = _run_node("""
const it = (key, parent, state) => ({ key, title: key, role: parent === undefined ? null : 'explorer', state: state || 'ready', parent: parent || null, after: [] });
const t = { run: 'running', events: [], turns: [{ entries: [] }],
  items: [it('c1'), it('x', 'c1'), it('y', 'c1'), it('z', 'x'), it('solo', null)] };
console.log(JSON.stringify(compactTimeline(t, null).map(r => [r.key, r.depth, r.kids])));
""")
    assert res == [["c1", 0, 3], ["x", 1, 1], ["z", 2, 0], ["y", 1, 0], ["solo", 0, 0]]


def test_item_thread_splits_the_card_from_the_discussion_and_counts_once():
    task = _question_task()
    ts = lambda n, **f: {"id": f"t1.{n}", "seq": n, "timestamp": 2000.0 + n, "kind": "msg", "author": "agent", **f}
    ev = lambda n, **f: {"id": f"t1#{n}", "seq": n, "timestamp": 2000.0 + n, "kind": "event", "author": "agent", **f}
    # an agent item: a failed first run (prior attempt), a report run (primary), then a person's reply and a reply run
    entries = [ts(1, action="ITEM", key="w", title="Work", role="implementer", author="human"),
               ts(5, action="REPORT", item="w", summary=S("done once")), ts(8, action="HUMAN_REPLY", item="w", author="Chuan", summary=S("more")),
               ts(10, action="REPORT", item="w", summary=S("done twice"))]
    events = [ev(2, action="AGENT_STARTED", item="w", role="implementer", session_id="s1"),
              ev(3, action="AGENT_FINISHED", started="t1#2", outcome="error", session_id="s1"),
              ev(4, action="AGENT_STARTED", item="w", role="implementer", session_id="s2"),
              ev(6, action="AGENT_FINISHED", started="t1#4", outcome="ok", session_id="s2"),
              ev(9, action="AGENT_STARTED", item="w", role="implementer", session_id="s2", work={"kind": "reply", "reply": "t1.8"}),
              ev(11, action="AGENT_FINISHED", started="t1#9", outcome="ok", session_id="s2")]
    item = {"key": "w", "title": "Work", "role": "implementer", "state": "done", "after": []}
    # a legacy human item answered by one plain (not open) reply
    legacy = [ts(21, action="ITEM", key="h", title="Pick", role="human", author="planner"),
              ts(22, action="HUMAN_REPLY", item="h", author="Chuan", summary=S("Use 8080"))]
    hitem = {"key": "h", "title": "Pick", "role": "human", "state": "done", "after": []}
    t = {"id": "t1", "run": "running", "files": [], "events": events, "turns": [{"entries": entries + legacy}], "items": [item, hitem]}
    res = _run_node(f"""
const t = {json.dumps(t)};
const a = itemThread(t, 'w'), h = itemThread(t, 'h');
console.log(JSON.stringify({{
  prim: a.card.primaryTurn && a.card.primaryTurn.n, prior: a.card.priorAttempts.map(x => x.n), out: a.card.output.kind,
  disc: a.discussionBlocks.map(b => b.kind + (b.turn ? ':' + b.turn.n : '')), n: a.messageCount, isRoot: 'isRoot' in a,
  hOut: h.card.output, hDisc: h.discussionBlocks.length, hN: h.messageCount,
  counts: [threadCounts(t).w.count, threadCounts(t).h.count],
}}));
""")
    # the latest run (turn 3) is the Deliverable; the failed turn 1 is its prior attempt
    assert res["prim"] == 3 and res["prior"] == [1] and res["out"] == "turn" and not res["isRoot"]
    # Gmail-style: Turn 2 (report) + reply + the settled Turn 3 output = 3 messages (session divider is not counted)
    assert res["disc"] == ["session:2", "turn:2", "reply"] and res["n"] == 3 and res["counts"][0] == 3
    assert res["hOut"]["kind"] == "reply" and res["hOut"]["text"] == "Use 8080" and res["hOut"]["author"] == "Chuan"
    # a question closed by one plain answer is single-pass: the answer is its card's output, not a reply
    assert res["hDisc"] == 0 and res["hN"] == 0 and res["counts"][1] == 0


def test_composer_status_is_only_the_live_reply_pipeline():
    bare = _question_task()
    res = _run_node(f"""
const t = {json.dumps(bare)}, it = itemByKey(t, 'q'), th = itemThread(t, 'q');
const run = {json.dumps(_question_task(running=True))}, rth = itemThread(run, 'q');
const text = (x) => x ? x.text : null;
console.log(JSON.stringify({{
  failed: text(composerStatus(it, th)),
  running: text(composerStatus(itemByKey(run, 'q'), rth)),
  done: text(composerStatus({{ ...it, state: 'done' }}, th)),
  dropped: text(composerStatus({{ ...it, state: 'dropped' }}, th)),
  plain: text(composerStatus({{ key: 'x', role: 'explorer', state: 'done' }}, {{ turns: [], comments: [], replies: [] }})),
  waiting: text(composerStatus({{ ...it }}, {{ turns: [], comments: [], replies: [{{ seq: 5, reject: false }}] }})),
  spent: text(composerStatus({{ ...it }}, {{ turns: [], comments: [], replies: [{{ seq: 5 }}] }}, {{ ...t, max_cost_usd: 0 }})),
  retry: text(composerStatus(it, {{ ...th, commentFailed: null, retryWaiting: true }})),
  composer: (() => {{ const m = composerModel(t, {{ ...it, form: {{ fields: [{{ name: 'a' }}] }} }}, th);
    return [m.placeholder, m.buttons[m.buttons.length - 1].label, m.buttons.some(b => b.act === 'resolve')]; }})(),
}}));
""")
    assert res["failed"] == "评论失败，请重试或重新输入"
    assert res["running"] is None and res["done"] is None and res["dropped"] is None and res["plain"] is None
    assert res["waiting"] == "等待助手回复" and res["spent"] == "预算耗尽，提高预算后可继续回复"
    assert res["retry"] == "正在重试，等待助手回复"
    assert res["composer"] == ["提交前与助手讨论…", "评论", False]


def test_zero_change_diffs_merge_events_and_auto_close_result_summary():
    """N=0 step diffs are no artifacts; a merge change reads as words; an auto-closed task's Result leads with
    the last step's report instead of the harness's boilerplate."""
    ent = lambda seq, action, **kw: {"id": f"e{seq}", "seq": seq, "action": action, "timestamp": "2026-11-01T10:00:00Z", **kw}
    items = [
        {"key": "audit", "title": "Audit", "role": "reviewer", "state": "done", "git": {"diff_ref": "refs/t33/audit.diff", "files": [], "added": 0, "deleted": 0}},
        {"key": "doc", "title": "Doc", "role": "implementer", "state": "done", "git": {"diff_ref": "refs/t33/doc.diff", "files": [{"path": "docs/a.md", "added": 3, "deleted": 0}], "added": 3, "deleted": 0}},
        {"key": "gate", "title": "Gate", "role": "logic", "state": "done"},
    ]
    entries = [ent(1, "REPORT", item="audit", summary=S("Audit found nothing.")),
               ent(2, "REPORT", item="doc", summary=S("Design spec written: tree-pair diffs per step.")),
               ent(3, "REPORT", item="gate", summary=S("routed")),
               ent(4, "RESOLVE_TASK", outcome="RESOLVED", summary=S("Every route reached done."))]
    task = {"id": "t33", "run": "closed", "outcome": "RESOLVED", "items": items, "turns": [{"entries": entries}], "events": [], "runs": []}
    res = _run_node(f"""
const t = {json.dumps(task)};
const arts = k => threadArtifacts(itemByKey(t, k), itemThread(t, k)).filter(a => a.diff).map(a => a.path);
const lead = (summary) => {{ const es = t.turns[0].entries; const c = {{ ...t, turns: [{{ entries: [...es.slice(0, 3), {{ ...es[3], summary }}] }}] }}; const m = renderResultCard(c, storyItems(c), null).out.model; return m.title + ' ' + m.bodyHtml; }};   // the headline is the title, its points the body
console.log(JSON.stringify({{
  audit: arts('audit'), doc: arts('doc'),
  merge: changeText({{ changes: {{ merge: {{ commit: '2172036abcdef', branch: 'blast/t34' }} }} }}),
  mergeSha: changeText({{ changes: {{ merge: {{ commit: '2172036abcdef' }} }} }}),
  other: changeText({{ changes: {{ max_cost_usd: 3, tags: ['a', 'b'], owner: null }} }}),
  generic: lead({{title: 'Every route reached done.', points: []}}),
  dropped: lead({{title: 'Every item is done or dropped.', points: ['doc (done)']}}), empty: lead(null),
  real: lead({{title: 'Shipped by hand.', points: ['Merged on main.']}}),
}}));
""")
    assert res["audit"] == [] and res["doc"] == ["refs/t33/doc.diff"], "a +0 −0 diff is no artifact"
    assert res["merge"] == "merge blast/t34 (2172036)" and res["mergeSha"] == "merge 2172036"
    assert res["other"] == "max cost usd 3 · tags a, b · owner none"
    for k in ("generic", "dropped", "empty"):
        assert "Design spec written" in res[k], (k, res[k])
        assert "Every route" not in res[k] and "routed" not in res[k]
    assert "Shipped by hand." in res["real"] and "<li>" in res["real"] and "Merged on main." in res["real"]


def test_merge_event_row_drops_the_repeated_reason():
    res = _run_node("""
const m = e => renderEventRow(e).model;
const a = m({ id: 'x', action: 'TASK_UPDATED', author: 'human', changes: { merge: { branch: 'blast/t35', commit: 'bd12ed1' } }, reason: 'merged as bd12ed1c28' });
console.log(JSON.stringify(a));
""")
    assert res["labelHtml"] == "<b>human</b> merged blast/t35 (bd12ed1)" and res["bodyHtml"] == ""


def test_result_diff_fallback_takes_latest_step_not_a_cumulative_sum():
    """Loading fallback: cumulative worktree step diffs are not summed, director steps are skipped."""
    res = _run_node("""
const st = (role, files) => ({ key: role + files.length, role, git: { diff_ref: 'r', files } });
const f = (a, d) => [{ path: 'a.py', added: a, deleted: d }];
const wt = resultDiff({ id: 't', worktree: '/w', items: [st('implementer', f(10, 1)), st('implementer', f(25, 3)), st('planner', f(99, 99))] }, null);
const plain = resultDiff({ id: 't', items: [st('implementer', f(10, 1)), st('implementer', f(5, 3))] }, null);
console.log(JSON.stringify({ wt: [wt.added, wt.deleted, wt.files.length], plain: [plain.added, plain.deleted] }));
""")
    assert res["wt"] == [25, 3, 1]
    assert res["plain"] == [15, 4]


def test_result_diff_live_worktree_overrides_an_old_merge_record():
    """A second round after a merge: total.source 'worktree' means unmerged, with Commit / Merge offered."""
    res = _run_node("""
const task = { id: 't', worktree: '/w', merge: { commit: 'abc1234', branch: 'blast/t', base: 'main' }, items: [] };
const f = [{ path: 'a.py', added: 2, deleted: 1 }];
const live = resultDiff(task, { source: 'worktree', state: 'active', files: f, added: 2, deleted: 1, dirty: true, uncommitted: 1, branch: 'blast/t', base: 'main' });
const done = resultDiff(task, { source: 'commit', state: 'merged', commit: 'abc1234', files: f, added: 2, deleted: 1, branch: 'blast/t' });
const card = changesCardModel(task, { source: 'worktree', state: 'active', files: f, added: 2, deleted: 1, dirty: true, uncommitted: 1, branch: 'blast/t' });
const parts = resultParts(task, { source: 'worktree', state: 'active', files: f, added: 2, deleted: 1, dirty: true, branch: 'blast/t' }, [], 'RESOLVED');
console.log(JSON.stringify({ live: [live.state, live.commit, live.added], done: [done.state, done.commit],
  card: [card.merged, card.canCommit, card.canMerge], chips: parts.chips.map(c => c.label) }));
""")
    assert res["live"] == ["unmerged", "", 2] and res["done"] == ["merged", "abc1234"]
    assert res["card"] == [False, True, True] and res["chips"] == ["unmerged"]


def test_result_parts_are_changes_chips_and_files_only():
    """resultParts is concise: { changes, chips, files }; no diff means no changes, and an unmerged diff / a
    non-resolved status become header chips."""
    res = _run_node("""
const st = { key: 'impl', role: 'implementer', state: 'done', git: { diff_ref: 'r', files: [{ path: 'a.py', added: 2, deleted: 1 }] } };
const diff = resultParts({ id: 't1', worktree: '/w', items: [st], turns: [{ entries: [] }], events: [], runs: [] }, { files: [{ path: 'a.py', added: 2, deleted: 1 }], added: 2, deleted: 1, state: 'active', branch: 'blast/t1' }, [{ path: 'refs/t1.1-handoff.md' }], 'ABANDONED');
const none = resultParts({ id: 't2', items: [], turns: [{ entries: [] }], events: [], runs: [] }, null, [], 'RESOLVED');
console.log(JSON.stringify({ keys: Object.keys(diff).sort(), chips: diff.chips.map(c => c.label), files: diff.files.map(f => f.path),
  changes: diff.changes && diff.changes.files, none: none.changes, noneChips: none.chips, noneFiles: none.files }));
""")
    assert res["keys"] == ["changes", "chips", "files"]
    assert res["chips"] == ["unmerged", "abandoned"] and res["files"] == ["refs/t1.1-handoff.md"] and res["changes"] == "1 file"
    assert res["none"] is None and res["noneChips"] == [] and res["noneFiles"] == []


def test_dashboard_fetch_dedup_title_restore_and_director_has_changes():
    html = ui_html().decode()
    assert "CHANGES_INFLIGHT[fk]" in html and "delete CHANGES_INFLIGHT[fk]" in html
    assert "document.title = t.title + ' · BLAST'" in html.split("function leaveItemRoute()")[1].split("function closeItem")[0]
    res = _run_node("var isServerMode = true;\n" + _functions(html, "hasChanges") + """
console.log(JSON.stringify({ d: hasChanges({ items: [{ role: 'planner', git: { diff_ref: 'r', files: [{ path: 'a' }] } }] }) }));
""")
    assert res["d"] is False


def test_yielded_parent_time_matches_in_story_and_right_timeline():
    """An item shows its FIRST run's start in the thread and the right timeline alike, so a parent that
    yielded a child never reads later than that child."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = PRELUDE + STORY_STUBS + _vars(
        html, "ROLE_HUE", "FOLDED", "QUIET", "ITEM_MARK", "streamState") + _functions(
        html, "entriesOf", "eventsOf", "isRunEvent", "timelineOf", "itemsOf", "itemByKey", "itemStateKey",
        "runModelName", "entryFiles", "storyState", "storyItems", "lastOf", "renderStoryBlock")
    script += """
const it = (key, parent) => ({key, title: key, role: 'reviewer', state: 'done', after: [], parent: parent || null,
  waits_for: null, result: 'ok', attempts: 0, turns: 0, cost_usd: 0});
const run = (item, a, b) => ({item, role: 'reviewer', author: 'x', started: item, started_at: a, finished_at: b, outcome: 'ok', active: false});
const rep = (seq, item) => ({id: 'e' + seq, seq, timestamp: 3600 * 9 + 700, action: 'REPORT', author: 'reviewer', item, summary: {title: 'ok', points: []}});
const task = {id: 't1', run: 'running', events: [], turns: [{entries: [rep(1, 'review-2/suite'), rep(2, 'review-2')]}],
  items: [it('review-2'), it('review-2/suite', 'review-2')],
  runs: [run('review-2', 3600 * 9 + 480, 3600 * 9 + 500), run('review-2/suite', 3600 * 9 + 600, 3600 * 9 + 700),
         run('review-2', 3600 * 9 + 720, 3600 * 9 + 800)]};
const s = storyItems(task);
const pastKeys = s.past.filter(b => b.kind === 'block').map(b => b.it.key);
const story = {};
Object.keys(s.byKey).forEach(k => { story[k] = renderStoryBlock(task, s.byKey[k]).model.meta; });
const rows = {};
const depths = {};
compactTimeline(task, '').forEach(r => { if (r.kind === 'item') { rows[r.key] = r.meta; depths[r.key] = r.depth; } });
console.log(JSON.stringify({pastKeys, story, rows, depths, parentThread: renderStoryBlock(task, s.byKey['review-2']).model.thread}));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"},
                                    capture_output=True, text=True, check=True).stdout)
    assert res["pastKeys"] == ["review-2"]  # yielded child lives in review-2's subthread, not top-level stream
    assert res["story"]["review-2"] == "09:08" and res["story"]["review-2/suite"] == "09:10"
    assert res["rows"] == res["story"]
    assert res["depths"] == {"review-2": 0, "review-2/suite": 1}  # right timeline keeps indented tree
    assert res["parentThread"]["label"] == "2 条消息"  # the yielded child + the parent's settled output
    assert [p["name"] for p in res["parentThread"]["people"]] == ["reviewer"]


def test_cli_flags_render_nowrap_and_paths_stay_plain():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = PRELUDE + """
console.log(JSON.stringify([renderLead(cleanLead("Use `--permission-mode` and --max-turns with `roles.py:5`.")), renderInline("pass --dry-run")]));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"},
                                    capture_output=True, text=True, check=True).stdout)
    out = " ".join(res)
    assert '<code class="hl-flag">--permission-mode</code>' in out
    assert '<code class="hl-flag">--max-turns</code>' in out and '<code class="hl-flag">--dry-run</code>' in out
    assert "<code>roles.py:5</code>" in out


def _node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    out = subprocess.run([node, "--input-type=module", "-e", PRELUDE + script], env={**os.environ, "TZ": "UTC"},
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def test_rich_markdown_headings_tables_code():
    res = _node(r"""
globalThis.window = globalThis;
console.log(JSON.stringify({
  h: renderRich('# A\n## B\n### C\n#### D\ntext'),
  t: renderRich('| a | b |\n|---|---|\n| 1 | 2 |'),
  c: renderRich('```js\nlet x = 1;\n```'),
}));
""")
    for n in "1234":
        assert f'<h{n} class="rich-h rich-h{n}">' in res["h"]
    assert '<div class="rich-table"><table><tr><th>a</th>' in res["t"] and res["t"].count("</table></div>") == 1
    assert "<pre><code>let x = 1;</code></pre>" in res["c"]


def test_rich_draws_markdown_lists_and_leaves_inline_chains_as_written():
    """A summary's points are its list; the prose-splitting band-aid (expandClauses) is gone."""
    res = _node(r"""
console.log(JSON.stringify({
  p: renderRich(summaryText({title: 'Findings', points: ['[ok] fine', '[high] bad thing', '[medium] meh']})),
  u: renderRich('HIGH: x broke. MEDIUM: y odd. LOW: z. OK: w'),
  n: renderRich('Steps:\n1) do a\n2) do b\n3) do c'),
  link: renderRich('see [pass](http://x.io) and [fail](http://y.io)'),
}));
""")
    assert res["p"].count("<li>") == 3 and res["p"].count("<ul>") == 1
    assert "<li>" not in res["u"]
    assert res["n"].count("<li>") == 3 and "<ol>" in res["n"]
    assert "<li>" not in res["link"]


def test_inline_highlighter_false_positives():
    res = _node(r"""
console.log(JSON.stringify({
  glob: renderInline('Bash(blast bb drop:*) and Bash(blast bb retry:*) allowed'),
  em: renderInline('this is *emphasis* ok'),
  en: renderInline('run on branch against main, tag CLI, user name'),
  real: renderInline('on branch feature-x and tag v1'),
  eg: renderInline('use it (e.g. here, i.e. there)'),
}));
""")
    assert "<em>" not in res["glob"] and "drop:*)" in res["glob"] and "retry:*)" in res["glob"]
    assert "<em>emphasis</em>" in res["em"]
    assert "<code>against</code>" not in res["en"] and "<code>CLI</code>" not in res["en"] and "<code>name</code>" not in res["en"]
    assert "<code>feature-x</code>" in res["real"]
    assert "<code>e.g</code>" not in res["eg"] and "<code>i.e</code>" not in res["eg"]


def test_reply_text_renders_markdown():
    res = _node(r"""
globalThis.window = globalThis;
console.log(JSON.stringify({
  b: renderReplyText('**bold** and [l](https://x.io) @fix', ['fix']),
  l: renderReplyText('- one [[refs/a.md]]\n- two', []),
  c: renderReplyText('before\n```js\nlet a = 1;\n```', []),
}));
""")
    assert "<strong>bold</strong>" in res["b"] and '<a href="https://x.io"' in res["b"] and '<span class="th-ref">@fix</span>' in res["b"]
    assert "<ul>" in res["l"] and '<span class="th-ref">[[refs/a.md]]</span>' in res["l"]
    assert "<pre><code>let a = 1;</code></pre>" in res["c"]


def test_right_timeline_form_facts_and_artifacts():
    """t43: compactTimeline carries the verdict icon / owes / facts (replies, after); taskArtifacts drops diffs and names the item."""
    task = {"id": "t43", "run": "running", "events": [], "turns": [{"entries": []}],
            "items": [
                {"key": "rev", "title": "Review", "role": "reviewer", "state": "done", "after": [], "result": "ok",
                 "cost_usd": 0.83, "constraints": ["Check it"],
                 "form": {"fields": [{"name": "verdict", "fill": "output"}, {"name": "findings", "fill": "output"}],
                          "values": {"verdict": "pass", "findings": "- one\n- two"}}},
                {"key": "impl", "title": "Impl", "role": "implementer", "state": "waiting", "after": ["rev", "p2"], "constraints": ["Do it"],
                 "form": {"fields": [{"name": "verdict", "fill": "output"}, {"name": "files", "fill": "input"}], "values": {}}},
                {"key": "bare", "title": "Bare", "role": "explorer", "state": "ready", "after": []},
                {"key": "p2", "title": "P2", "role": "explorer", "state": "ready", "after": []},
                {"key": "live", "title": "Live", "role": "explorer", "state": "running", "after": [], "constraints": ["Verify it"], "result": "earlier try"},
            ],
            "runs": [{"item": "rev", "role": "reviewer", "author": "x", "started_at": 100, "finished_at": 150, "model": "claude-opus-5-5", "outcome": "ok", "cost_usd": 0.83},
                     {"item": "rev", "role": "reviewer", "author": "x", "started_at": 200, "finished_at": 210, "model": "claude-opus-5-5", "outcome": "ok"}]}
    res = _run_node(f"""
const t = {json.dumps(task)};
const rows = {{}}; compactTimeline(t, 'impl').forEach(r => {{ if (r.kind === 'item') rows[r.key] = r; }});
const mk = (k, git) => {{ const it = {{ ...itemByKey(t, k), git }}; return threadArtifacts(it, itemThread(t, k)); }};
console.log(JSON.stringify({{ rows, summary: timelineSummary(t), arts: taskArtifacts(t, 'impl'),
  withDiff: mk('rev', {{ diff_ref: 'refs/t43/rev.diff', files: ['a'], added: 1, deleted: 0 }}).map(a => [a.path, a.diff, a.item]) }}));
""")
    rev = res["rows"]["rev"]
    assert rev["verdict"] == {"k": "verdict", "v": "pass", "tone": "pass", "icon": "✓"}
    assert "chips" not in rev and "longs" not in rev, "findings (and any other output field) stay in the thread, not on the row"
    assert rev["facts"] == [], "a run's numbers (model, duration, cost, turns) are not on the timeline"
    assert rev["accept"] == ""
    impl = res["rows"]["impl"]
    assert impl["owes"] == ["verdict"] and impl["facts"] == [{"k": "after", "v": "after p2"}] and impl["accept"] == "Do it"
    bare = res["rows"]["bare"]
    assert bare["facts"] == [] and bare["verdict"] is None and bare["owes"] == []
    live = res["rows"]["live"]
    assert live["st"] == "running" and live["accept"] == "" and live["preview"] == "", "a working item shows no text under its title"
    assert res["summary"] == "1/5 done · $0.83 · 1m"
    assert all(not a["diff"] for a in res["arts"])
    assert res["withDiff"] == [["refs/t43/rev.diff", True, "rev"]], "threadArtifacts keeps diffs for its callers"


def test_timeline_summary_cost_matches_plan_cost_with_planner_runs():
    """t44: the right-panel summary cost is the task header's planCost, planner/director runs included."""
    task = {"id": "t44", "run": "running", "events": [], "turns": [{"entries": []}],
            "items": [{"key": "a", "title": "A", "role": "implementer", "state": "done", "after": [], "cost_usd": 0.5}],
            "runs": [{"item": "a", "role": "implementer", "started_at": 1, "finished_at": 61, "outcome": "ok", "cost_usd": 0.5},
                     {"item": "plan", "role": "planner", "started_at": 0, "finished_at": 1, "outcome": "ok", "cost_usd": 0.25}]}
    res = _run_node(f"""
const t = {json.dumps(task)};
console.log(JSON.stringify({{ summary: timelineSummary(t), plan: planCost(t) }}));
""")
    assert res["plan"] == 0.75
    assert "$0.75" in res["summary"] and "$0.5" not in res["summary"].replace("$0.75", "")


def _node_json(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    out = subprocess.run([node, "--input-type=module", "-e", PRELUDE + script], env={**os.environ, "TZ": "UTC"},
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def test_legacy_director_is_one_block_and_workers_stay_cards():
    task = {"id": "t1", "runs": [{"item": "explore", "role": "explorer", "started_at": 16, "finished_at": 18, "outcome": "ok"}], "items": [
        {"key": "planner", "role": "planner", "title": "planner", "state": "done", "after": []},
        {"key": "explore", "role": "explorer", "title": "Explore", "state": "done", "after": [], "by": "planner", "under": "t1.3", "added_at": 12},
        {"key": "fix", "role": "implementer", "title": "Fix", "state": "ready", "after": [], "by": "planner", "under": "t1.4", "added_at": 19},
        {"key": "q1", "role": "human", "title": "Confirm?", "state": "ready", "after": [], "by": "planner", "under": "t1.4", "added_at": 19},
        {"key": "ask-done", "role": "human", "title": "Done?", "state": "waiting", "waits_for": "answer", "parent": "planner", "after": [], "added_at": 21}],
        "turns": [{"entries": [
        {"id": "t1.1", "seq": 1, "timestamp": 10, "action": "HUMAN_REPLY", "author": "human", "item": "planner", "kind": "msg", "summary": {"title": "do it", "points": []}},
        {"id": "t1.3", "seq": 2, "timestamp": 15, "action": "REPORT", "author": "planner", "item": "planner", "kind": "msg", "summary": {"title": "planned", "points": []}},
        {"id": "t1.2", "seq": 3, "timestamp": 19, "action": "WAKE", "author": "blast", "item": "planner", "kind": "msg", "why": "idle"},
        {"id": "t1.4", "seq": 4, "timestamp": 20, "action": "REPORT", "author": "planner", "item": "planner", "kind": "msg", "summary": {"title": "again", "points": []}},
        {"id": "t1.5", "seq": 5, "timestamp": 21, "action": "YIELD", "author": "planner", "item": "planner", "kind": "msg", "summary": {"title": "planner yields ask-done", "points": []}}]}]}
    res = _node_json(f"""
const s = storyItems({json.dumps(task)});
console.log(JSON.stringify({{past: s.past.map(x => x.kind + ':' + (x.e ? x.e.action : x.it.key)),
  questions: s.byKey.planner.questions.map(q => q.it.key),
  history: s.byKey.planner.entries.map(e => e.id),
  future: s.future.map(b => b.it.key),
  nested: Object.fromEntries(Object.entries(s.nested).map(([k, v]) => [k, v.map(b => b.it.key)]))}}));
""")
    assert res["past"] == ["block:planner", "block:explore"]
    assert res["history"] == ["t1.1", "t1.3", "t1.2", "t1.4", "t1.5"]
    assert res["future"] == ["fix"]
    assert res["questions"] == ["q1", "ask-done"]
    assert res["nested"] == {}

    task["items"][0]["state"] = "running"
    task["runs"].append({"item": "planner", "role": "planner", "model": "claude-opus-4-6", "started_at": 25, "active": True})
    res2 = _node_json(f"""
const t = {json.dumps(task)};
console.log(JSON.stringify({{kinds: storyItems(t).past.map(x => x.kind), tail: renderPlanTail(t).model.labelHtml}}));
""")
    assert res2["kinds"] == ["block", "block"]
    assert res2["tail"] == "<b>planner</b> working"


def test_planner_is_not_counted_in_done_total_and_task_dock_model_follows_the_single_run_axis():
    task = {"id": "t1", "run": "running", "director": "none", "drained_waiting": True,
            "items": [{"key": "planner", "role": "planner", "state": "done"}, {"key": "a", "role": "implementer", "state": "done"}],
            "runs": [{"item": "planner", "cost_usd": 1.0}, {"item": "a", "cost_usd": 2.0}]}
    res = _node_json(f"""
const t = {json.dumps(task)};
const dock = (o) => taskDockModel(Object.assign({{}}, t, o));
console.log(JSON.stringify({{sum: timelineSummary(t), person: dock({{}}), directed: dock({{director: null}}), paused: dock({{run: 'paused'}}),
  draft: dock({{run: 'draft'}}), closed: dock({{run: 'closed', outcome: 'RESOLVED'}})}}));
""")
    assert res["sum"].startswith("1/1 done") and "$3.00" in res["sum"]   # planner out of done/total, in the spend
    p = res["person"]
    assert p["state"] == "running" and p["drained"] and p["input"] and "you direct" in p["status"]
    assert [(d["label"], d["change"]) for d in p["drive"]] == [("⏸ Pause", {"state": "pause"})]   # one control per run state
    assert [d["change"] for d in res["directed"]["drive"]] == [{"state": "pause"}]
    assert [(d["label"], d["change"]) for d in res["paused"]["drive"]] == [("▶ Resume", {"state": "resume"})]
    d = res["draft"]
    assert d["state"] == "draft" and d["status"] == "Draft · not started" and d["input"]
    assert [(x["label"], x["change"]) for x in d["drive"]] == [("▶ Start", {"state": "start"})]
    assert not res["paused"]["input"] and not res["closed"]["input"]
    assert res["closed"]["drive"][0]["change"] == {"state": "resume"} and "RESOLVED" in res["closed"]["status"]


def test_staged_items_sink_to_planned_and_fix_detours_nest_logically_before_later_phases():
    """t62 topology: staged later phases map to planned (with a 'staged' chip) at the bottom of the main timeline,
    and replanned fix -> re-review chains nest as a detour branch under the failed review before Phase 2 in RightTimeline."""
    task = {
        "id": "t62", "run": "running", "director": None,
        "items": [
            {"key": "phase1", "title": "Phase 1", "role": "implementer", "state": "done", "after": [], "next": "review1", "next_chosen": "review1"},
            {"key": "review1", "title": "Review 1", "role": "reviewer", "state": "done", "after": ["phase1"],
             "next": {"pass": "phase2", "fail": None}, "next_chosen": None,
             "form": {"fields": [{"name": "verdict", "fill": "output", "halt_on": ["fail"]}], "values": {"verdict": "fail"}}},
            {"key": "phase2", "title": "Phase 2", "role": "implementer", "state": "staged", "stored": "staged", "after": [], "next": "review2"},
            {"key": "review2", "title": "Review 2", "role": "reviewer", "state": "staged", "stored": "staged", "after": ["phase2"], "next": "done"},
            {"key": "review1/run-tests", "title": "Run tests", "role": "implementer", "state": "done", "parent": "review1", "after": []},
            {"key": "planner", "title": "Planner", "role": "planner", "state": "done", "after": []},
            {"key": "fix1", "title": "Phase 1 fix", "role": "implementer", "state": "done", "after": [], "next": "review1b", "next_chosen": "review1b",
             "refs": [{"type": "record", "value": "t62.19"}]},
            {"key": "review1b", "title": "Re-review 1", "role": "reviewer", "state": "waiting", "after": ["fix1"],
             "next": {"pass": "phase2", "fail": None}},
        ],
        "runs": [
            {"item": "phase1", "role": "implementer", "started_at": 10, "finished_at": 20, "outcome": "ok"},
            {"item": "review1", "role": "reviewer", "started_at": 21, "finished_at": 40, "outcome": "ok"},
            {"item": "review1/run-tests", "role": "implementer", "started_at": 25, "finished_at": 35, "outcome": "ok"},
            {"item": "fix1", "role": "implementer", "started_at": 50, "finished_at": 60, "outcome": "ok"},
        ],
        "turns": [{"entries": [
            {"id": "t62.19", "seq": 19, "timestamp": 40, "kind": "msg", "action": "REPORT", "item": "review1",
             "author": "claude-reviewer", "summary": {"title": "Fail", "points": []}},
        ]}],
        "events": [],
    }
    res = _node_json(f"""
const t = {json.dumps(task)};
const s = storyItems(t);
const p2Block = renderStoryBlock(t, s.byKey['phase2']).model;
const rows = compactTimeline(t, '');
const p2In = inputContext(t, 'phase2');
// Final-step detour (no downstream phase to rejoin, cites failed report) + N=0 normal sequential step (not halted)
const tEnd = {{
  id: 'tEnd', run: 'running', events: [], runs: [
    {{ item: 'r', role: 'reviewer', started_at: 1, finished_at: 2, outcome: 'ok' }},
    {{ item: 'ok1', role: 'explorer', started_at: 3, finished_at: 4, outcome: 'ok' }},
  ],
  turns: [{{ entries: [{{ id: 'tEnd.1', seq: 1, timestamp: 2, kind: 'msg', action: 'REPORT', item: 'r', summary: {{ title: 'Fail', points: [] }} }}] }}],
  items: [
    {{ key: 'r', title: 'Final review', role: 'reviewer', state: 'done', after: [], next: 'done', next_chosen: null,
       form: {{ fields: [{{ name: 'verdict', fill: 'output', halt_on: ['fail'] }}], values: {{ verdict: 'fail' }} }} }},
    {{ key: 'f', title: 'Final fix', role: 'implementer', state: 'running', after: [], refs: [{{ type: 'record', value: 'tEnd.1' }}] }},
    {{ key: 'ok1', title: 'Explore', role: 'explorer', state: 'done', after: [], next: 'done', next_chosen: 'done' }},
    {{ key: 'ok2', title: 'Implement next', role: 'implementer', state: 'ready', after: [], added_at: 10 }},
  ],
}};
console.log(JSON.stringify({{
  p2StoryState: storyState(s.byKey['phase2'].it),
  futureKeys: s.future.map(b => b.it.key),
  p2Tag: p2Block.tag,
  p2StateTip: p2Block.stateTip,
  rows: rows.map(r => [r.key, r.depth, !!r.detour, r.st, r.meta]),
  p2In: p2In.map(c => [c.kind, c.key, c.note]),
  endRows: compactTimeline(tEnd, '').map(r => [r.key, r.depth, !!r.detour]),
}}));
""")
    assert res["p2StoryState"] == "planned"
    assert res["futureKeys"] == ["review1b", "phase2", "review2"]
    assert res["p2Tag"] == "staged" and res["p2StateTip"] == "Staged"
    assert [r[:3] for r in res["rows"]] == [
        ["phase1", 0, False],
        ["review1", 0, False],
        ["review1/run-tests", 1, False],
        ["fix1", 1, True],
        ["review1b", 1, True],
        ["phase2", 0, False],
        ["review2", 0, False],
    ]
    assert res["rows"][5][3:] == ["planned", "staged"]
    assert res["p2In"] == [["after", "review1b", "next"]]
    assert res["endRows"] == [["r", 0, False], ["f", 1, True], ["ok1", 0, False], ["ok2", 0, False]]


def test_question_card_deduplicates_other_surfaces_under_any_director_and_avoids_duplicate_processing():
    """t53/t71 lifecycle: a question card yielded by planner or planner@replan-N surfaces on the main thread,
    deduplicates a redundant 'other' option into the Other placeholder, submits all answered fields,
    stays static once settled (no duplicate processing spinner), while the running planner owns the live indicator."""
    res = _node_json(r"""
const fields = [
  { name: 'mechanism', type: 'choice', label: 'Which mechanism?', background: 'See `extractor.py:183`.',
    options: ['sidecar', 'hook'], recommended: 'sidecar', allow_other: true, required: true, fill: 'person' },
  { name: 'action', type: 'choice', label: 'Add PROGRESS action?', background: 'Keep out of `ITEM_ACTIONS`.',
    options: ['new PROGRESS action', 'other'], option_notes: { other: 'Give another name or shape in Other' },
    recommended: 'new PROGRESS action', allow_other: true, required: true, fill: 'person' },
  { name: 'interval', type: 'choice', label: 'How often?', background: 'Timeout is 1800s.',
    options: ['600s', '300s'], recommended: '600s', allow_other: true, required: true, fill: 'person' },
];
const mkTask = (askState, plannerState, extraEntries = [], directorKey = 'planner@replan-2') => ({
  id: 't53', run: 'running', events: [],
  runs: [{ item: directorKey, role: 'planner', started_at: 10, finished_at: plannerState === 'running' ? 0 : 20, outcome: plannerState === 'running' ? '' : 'ok', active: plannerState === 'running' }],
  items: [
    { key: directorKey, title: 'Re-plan the task', role: 'planner', state: plannerState, after: [] },
    { key: 'ask-cp', title: 'Approve checkpoints', role: 'human', state: askState,
      waits_for: askState === 'done' ? null : 'answer', parent: directorKey, by: directorKey, after: [],
      form: { fields, values: askState === 'done' ? { mechanism: 'sidecar', action: 'new PROGRESS action', interval: '600s' } : {} } },
  ],
  turns: [{ entries: [
    { id: 't53.1', seq: 1, timestamp: 15, kind: 'msg', action: 'YIELD', author: 'planner', item: directorKey, children: ['ask-cp'] },
    ...extraEntries,
  ] }],
});
const openTask = mkTask('waiting', 'waiting');
const sOpen = storyItems(openTask);
const cm = cardModel(openTask.items[1], '', {});
const body = submitBody(cm);
const procTask = mkTask('done', 'running', [
  { id: 't53.2', seq: 2, timestamp: 30, kind: 'msg', action: 'REPORT', author: 'human', item: 'ask-cp',
    summary: { title: body.summary, points: [] } },
], 'planner');
delete procTask.runs[0].started_at;
const sProc = storyItems(procTask);
const mProc = renderStoryBlock(procTask, sProc.byKey['ask-cp']).model;
const settledTask = mkTask('done', 'done', [
  { id: 't53.2', seq: 2, timestamp: 30, kind: 'msg', action: 'REPORT', author: 'human', item: 'ask-cp',
    summary: { title: body.summary, points: [] } },
  { id: 't53.3', seq: 3, timestamp: 45, kind: 'msg', action: 'REPORT', author: 'planner', item: 'planner@replan-2',
    summary: { title: 'Added impl step.', points: [] } },
]);
const sSettled = storyItems(settledTask);
const mSettled = renderStoryBlock(settledTask, sSettled.byKey['ask-cp']).model;
console.log(JSON.stringify({
  openFuture: sOpen.future.map(b => b.it.key),
  q2Options: cm.fields[1].options,
  q2Placeholder: cm.fields[1].other_placeholder,
  submitBody: body,
  procPastKinds: sProc.past.map(b => b.kind + ':' + (b.it ? b.it.key : '')),
  procLine: mProc.processing,
  procQa: mProc.answers.map(({ f, value }) => ({ name: f.name, value })),
  procBodyHtml: mProc.bodyHtml,
  settledPast: sSettled.past.filter(b => b.kind === 'block').map(b => b.it.key),
  settledProc: mSettled.processing,
}));
""")
    assert res["openFuture"] == []
    assert res["q2Options"] == ["new PROGRESS action"]
    assert res["q2Placeholder"] == "Give another name or shape"
    assert res["submitBody"] == {
        "form": {"mechanism": "sidecar", "action": "new PROGRESS action", "interval": "600s"},
        "summary": "mechanism: sidecar",
    }
    assert res["procPastKinds"] == ["block:planner"]
    assert res["procLine"] == ""
    assert [(a["name"], a["value"]) for a in res["procQa"]] == [
        ("mechanism", "sidecar"), ("action", "new PROGRESS action"), ("interval", "600s"),
    ]
    assert res["procBodyHtml"] == ""
    assert res["settledPast"] == ["planner@replan-2"]
    assert res["settledProc"] == ""


def test_changes_card_model_and_dashboard_close_summary():
    """changesCardModel accurately distinguishes dirty worktree, clean unmerged worktree, merged worktree,
    and non-worktree step diffs; closing from dashboard shows the last step's summary instead of boilerplate."""
    res = _node_json(r"""
const baseTask = {
  id: 't64', label: 't64', title: 'Draft tasks', run: 'running', worktree: true,
  turns: [{ entries: [{ id: 't64.2', seq: 2, timestamp: 20, kind: 'msg', action: 'REPORT', item: 'impl', author: 'i',
    summary: { title: 'Default declare to draft.', points: [] } }] }],
  events: [], runs: [],
  items: [
    { key: 'impl', role: 'implementer', state: 'done', git: { diff_ref: 'refs/t64/impl.diff', files: [{ path: 'a.py', added: 12, deleted: 3 }], added: 12, deleted: 3 } },
    { key: 'rev', role: 'reviewer', state: 'done', form: { fields: [], values: { verdict: 'pass' } } },
  ],
};
const blocked = [{blocked: ['bm-ui']}, {waiting_on_person: ['q']}, {timeline_status: {blocks_merge: true}}]
  .flatMap(gate => [true, false].map(dirty => changesCardModel({...baseTask, ...gate},
    {source: 'worktree', state: 'active', dirty, ahead: 1, files: [{path: 'x'}]})));
const dirtyWt = changesCardModel(baseTask, { source: 'worktree', state: 'active', branch: 'blast/t64', base: 'main',
  dirty: true, uncommitted: 2, ahead: 1, files: [{ path: 'a.py', added: 12, deleted: 3 }], added: 12, deleted: 3 });
const cleanWt = changesCardModel(baseTask, { source: 'worktree', state: 'active', branch: 'blast/t64', base: 'main',
  dirty: false, uncommitted: 0, ahead: 1, head: 'abcdef1234', files: [{ path: 'a.py', added: 12, deleted: 3 }], added: 12, deleted: 3 });
const mergedWt = changesCardModel({ ...baseTask, merge: { commit: '9876543210', branch: 'blast/t64', base: 'main' } },
  { source: 'commit', state: 'merged', branch: 'blast/t64', base: 'main', commit: '9876543210', dirty: false,
    files: [{ path: 'a.py', added: 12, deleted: 3 }], added: 12, deleted: 3 });
const nonWtClean = changesCardModel({ ...baseTask, worktree: false },
  { source: 'none', dirty: false, uncommitted: 0, branch: 'main', head: '11223344', files: [] });
const nonWtDirty = changesCardModel({ ...baseTask, worktree: false },
  { source: 'none', dirty: true, uncommitted: 1, branch: 'main', head: '11223344', files: [] });
const closedTask = { ...baseTask, run: 'closed', outcome: 'RESOLVED', turns: [{ entries: [...baseTask.turns[0].entries,
  { id: 't64.9', seq: 9, action: 'RESOLVE_TASK', outcome: 'RESOLVED', summary: { title: 'Closed from the dashboard', points: [] } }] }] };
const closedRes = renderResultCard(closedTask, storyItems(closedTask), null).out.model;
const rec = { ...baseTask, merge: { commit: '9876543210', branch: 'blast/t64', base: 'main' } };
const recordedBase = changesCardModel(rec, { source: 'commit', commit: '9876543210', base: 'dev', files: [{ path: 'a.py', added: 1, deleted: 0 }] });
const again = changesCardModel(rec, { source: 'worktree', state: 'active', branch: 'blast/t64', base: 'main', dirty: true, uncommitted: 1,
  files: [{ path: 'a.py', added: 1, deleted: 0 }] });
console.log(JSON.stringify({ blocked, dirtyWt, cleanWt, mergedWt, nonWtClean, nonWtDirty, closedTitle: closedRes.title, recordedBase, again }));
""")
    for card in res["blocked"]:
        assert not card["canMerge"] and card["primaryAct"] != "merge" and card["canReview"]
        assert "暂不能合并" in card["headline"] and card["review"] is None
    assert res["dirtyWt"]["canCommit"] is True and res["dirtyWt"]["canMerge"] is True and res["dirtyWt"]["primaryAct"] == "merge"
    assert res["dirtyWt"]["review"]["label"] == "评审：通过"
    assert res["cleanWt"]["canCommit"] is False and res["cleanWt"]["canMerge"] is True and res["cleanWt"]["primaryAct"] == "merge"
    assert res["mergedWt"]["canCommit"] is False and res["mergedWt"]["canMerge"] is False and res["mergedWt"]["primaryAct"] == ""
    assert res["nonWtClean"]["filesCount"] == "1 file" and res["nonWtClean"]["canCommit"] is False and res["nonWtClean"]["primaryAct"] == ""
    assert res["nonWtDirty"]["filesCount"] == "1 file" and res["nonWtDirty"]["canCommit"] is True and res["nonWtDirty"]["primaryAct"] == "commit"
    assert res["closedTitle"] == "Default declare to draft."
    assert res["recordedBase"]["headline"] == "已合并至 main" and res["recordedBase"]["base"] == "main"
    assert res["again"]["merged"] is False and res["again"]["canMerge"] is True


def test_show_changes_card_on_live_worktree_when_nothing_runs():
    """The card shows for a drained task, for any task (closed, paused) whose worktree is live while nothing runs,
    and for good once the task ended in a merge or commit."""
    res = _node_json(r"""
const live = { source: 'worktree', dirty: true, ahead: 0, files: [{ path: 'a.py', added: 1, deleted: 0 }] };
const ahead = { ...live, dirty: false, ahead: 2 };
const clean = { ...live, dirty: false, ahead: 0 };
const t = (o) => ({ id: 't1', run: 'paused', items: [{ key: 'a', state: 'done' }], ...o });
console.log(JSON.stringify({
  closedLive: showChangesCard(t({ run: 'closed' }), live),
  pausedAhead: showChangesCard(t({}), ahead),
  runningLive: showChangesCard(t({ run: 'running' }), live),
  itemRunning: showChangesCard(t({ items: [{ key: 'a', state: 'running' }] }), live),
  plannerRunning: showChangesCard(t({ active_run: { role: 'planner' } }), live),
  cleanNonDrained: showChangesCard(t({}), clean),
  noFiles: showChangesCard(t({}), { ...live, files: [] }),
  commitSource: showChangesCard(t({ run: 'closed' }), { source: 'commit', commit: 'abc1234', dirty: false, files: live.files }),
  noTotal: showChangesCard(t({}), null),
  closedMerged: showChangesCard(t({ run: 'closed', merge: { commit: 'abc1234' } }), null),
  runningMerged: showChangesCard(t({ run: 'running', merge: { commit: 'abc1234' }, items: [{ key: 'a', state: 'running' }] }), null),
  closedNone: showChangesCard(t({ run: 'closed' }), { source: 'none', files: [] }),
  drained: showChangesCard(t({ run: 'running', drained_waiting: true }), clean),
}));
""")
    assert res["closedLive"] and res["pausedAhead"] and res["runningLive"]
    assert res["commitSource"] and res["closedMerged"]
    assert not (res["runningMerged"] or res["closedNone"])
    assert not (res["itemRunning"] or res["plannerRunning"] or res["cleanNonDrained"] or res["noFiles"]
                or res["noTotal"] or res["drained"])


def test_closing_result_gives_every_closed_task_exactly_one_card():
    """The closing record of a story (storyItems().closing) and its card: the close REPORT the resolve names, else the resolve's own words, else the latest substantive
    REPORT, else a bare "Result" with its status; the REPORT it shows is named so the stream draws it once."""
    res = _node_json(r"""
const e = (seq, action, o) => ({ id: 't1.' + seq, seq, timestamp: seq, kind: 'msg', action, ...o });
const S = title => ({ title, points: [] });
const planner = { key: 'planner', role: 'planner', state: 'done' };
const impl = { key: 'impl', role: 'implementer', state: 'done' };
const task = (entries, items = [planner, impl]) => ({ id: 't1', run: 'closed', outcome: 'RESOLVED', items, turns: [{ entries }], events: [], runs: [] });
const resolve = (seq, title, refs = []) => e(seq, 'RESOLVE_TASK', { outcome: 'RESOLVED', summary: S(title), refs: refs.map(value => ({ type: 'record', value })) });
const pick = t => { const s = storyItems(t), c = s.closing, m = renderResultCard(t, s, null).out.model;
  return { title: m.title, report: c.report ? c.report.id : '', block: c.block ? c.block.it.key : '', tag: m.tag,
    twice: s.past.filter(x => !x.covered && x.e && c.report && x.e.id === c.report.id).length }; };
const work = e(1, 'REPORT', { item: 'impl', summary: S('Step done.') });
console.log(JSON.stringify({
  persistent: pick(task([work, e(2, 'REPORT', { item: 'planner', close: true, summary: S('All shipped.') }), resolve(3, 'All shipped.', ['t1.2'])])),
  dashboard: pick(task([work, e(2, 'HUMAN_REPLY', { item: 'planner', summary: S('status?') }),
    e(3, 'REPORT', { item: 'planner', summary: S('Planner conclusion.') }),
    e(4, 'REPORT', { item: 'planner', summary: S('Dispatched more.') }), e(5, 'DROP', { author: undefined, keys: [] }),
    resolve(6, 'Closed from the dashboard')], [planner, impl, { key: 'w', role: 'implementer', state: 'dropped', by: 'planner', added_at: 4 }])),
  child: pick(task([e(1, 'REPORT', { item: 'impl/sub', close: true, summary: S('From the branch.') }), resolve(2, 'From the branch.', ['t1.1'])],
    [impl, { key: 'impl/sub', role: 'planner', state: 'done', parent: 'impl' }])),
  fallback: pick(task([work, resolve(2, 'Task resolved as RESOLVED')])),
  words: pick(task([work, resolve(2, 'Done by hand.')])),
  bare: pick(task([resolve(1, 'Closed from the dashboard')], [])),
  open: storyItems({ ...task([work]), run: 'running' }).closing,
}));
""")
    assert res["persistent"] == {"title": "All shipped.", "report": "t1.2", "block": "planner", "tag": "Resolved", "twice": 0}
    assert res["dashboard"]["title"] == "Planner conclusion." and res["dashboard"]["report"] == "t1.3", "routing replies are skipped"
    assert res["child"]["title"] == "From the branch." and res["child"]["report"] == "t1.1"
    assert res["fallback"]["title"] == "Step done." and res["fallback"]["block"] == "impl"
    assert res["words"]["title"] == "Done by hand." and res["words"]["report"] == ""
    assert res["bare"] == {"title": "Resolved", "report": "", "block": "", "tag": "", "twice": 0}
    assert res["open"] is None


# ---- docs/design/branch-routing-and-waterfall.md, Phase 2: one thread continuum, signal-only planner turns ----

def _msg(n, **f):
    return {"id": f"t1.{n}", "seq": n, "timestamp": float(n), "kind": "msg", **f}


def _ev(n, **f):
    return {"id": f"t1#{n}", "seq": n, "timestamp": float(n), "kind": "event", **f}


def test_a_single_pass_item_has_no_replies_and_grows_a_thread_on_a_reply_or_a_child():
    """Stage A: one run, one REPORT, nothing after: 0 messages. Stage B: a person's reply or a yielded child makes it
    a conversation, and the settled output then counts too (Gmail-style 0 -> 2), adding its author as a participant."""
    def task(extra_entries=(), extra_items=()):
        entries = [_msg(1, action="ITEM", key="w", title="Work", role="implementer", author="planner"),
                   _msg(3, action="REPORT", item="w", author="claude-implementer", summary=S("did it"))] + list(extra_entries)
        events = [_ev(2, action="AGENT_STARTED", item="w", role="implementer", author="claude-implementer"),
                  _ev(4, action="AGENT_FINISHED", started="t1#2", outcome="ok")]
        items = [{"key": "w", "title": "Work", "role": "implementer", "state": "done", "after": []}] + list(extra_items)
        return {"id": "t1", "run": "running", "files": [], "events": events, "turns": [{"entries": entries}], "items": items}
    atomic = task()
    replied = task([_msg(5, action="HUMAN_REPLY", item="w", author="Chuan", summary=S("why?"), open=True)])
    child = task([_msg(5, action="ITEM", key="c", title="Ask", role="human", author="claude-implementer", parent="w")],
                 [{"key": "c", "title": "Ask", "role": "human", "state": "done", "parent": "w", "after": []}])
    res = _run_node(f"""
const pick = t => {{ const th = itemThread(t, 'w'); const l = threadLink(t, itemByKey(t, 'w')); return [th.hasOwnOutput, th.messageCount, threadCounts(t).w.count, !!l, l ? l.people.map(p => p.name) : []]; }};
console.log(JSON.stringify({{ atomic: pick({json.dumps(atomic)}), replied: pick({json.dumps(replied)}), child: pick({json.dumps(child)}) }}));
""")
    assert res["atomic"] == [True, 0, 0, False, []], "single-pass: no fake '1 条消息' micro-subthread"
    assert res["replied"] == [True, 2, 2, True, ["Chuan", "implementer"]], "Output + Reply = 2 messages"
    assert res["child"] == [True, 2, 2, True, ["you", "implementer"]], "yield child + Output = 2 messages"



def _thread_root_task(child_state="running", root_state="ready", close=False):
    entries = [_msg(1, action="ITEM", key="planner", title="planner", role="planner", author="human"),
               _msg(2, action="ITEM", key="th", title="Fix the pipeline", role=None, author="claude-planner", by="planner"),
               _msg(3, action="ITEM", key="ex", title="Explore", role="explorer", parent="th", author="claude-planner"),
               _msg(4, action="ITEM", key="im", title="Implement", role="implementer", parent="th", author="claude-planner"),
               _msg(11, action="REPORT", item="ex", author="claude-explorer", summary=S("Root cause: the cache key"))]
    if close:
        entries.append(_msg(31, action="REPORT", item="th", author="blast", summary=S("Cache key fixed")))
    runs = [{"item": "ex", "role": "explorer", "author": "claude-explorer", "started_at": 10, "finished_at": 12, "outcome": "ok"},
            {"item": "im", "role": "implementer", "author": "claude-implementer", "started_at": 20,
             "finished_at": 30 if child_state == "done" else None, "outcome": "ok"}]
    items = [{"key": "planner", "role": "planner", "title": "planner", "state": "done", "after": []},
             {"key": "th", "role": None, "title": "Fix the pipeline", "state": root_state, "after": [], "by": "planner", "added_at": 2,
              "thread_git": {"files": ["a.py", "b.py"], "added": 7, "deleted": 2, "steps": 1},
              "thread_verdict": "pass" if close else None},
             {"key": "ex", "role": "explorer", "title": "Explore", "state": "done", "after": [], "parent": "th", "added_at": 3},
             {"key": "im", "role": "implementer", "title": "Implement", "state": child_state, "after": ["ex"], "parent": "th", "added_at": 4}]
    return {"id": "t1", "run": "running", "files": [], "events": [], "runs": runs, "turns": [{"entries": entries}], "items": items}


def test_a_thread_root_sits_at_its_first_step_and_is_headed_as_a_container():
    """Stage C: a role-less root is one card at its thread's first run, running while a step runs, headed as a
    container (not the planner) with the latest takeaway, the rolled-up diff and its steps as replies; no output of its own."""
    live, done = _thread_root_task(), _thread_root_task("done", "done", close=True)
    res = _run_node(f"""
const out = t => {{
  const s = storyItems(t), b = s.byKey.th, m = renderStoryBlock(t, b).model, th = itemThread(t, 'th');
  return {{ past: s.past.filter(x => x.kind === 'block').map(x => x.it.key), future: s.future.map(x => x.it.key),
    ts: b.ts, st: m.st, role: m.role, title: m.title, body: m.bodyHtml, diff: m.diff, outcome: m.outcome && m.outcome.v,
    label: m.thread && m.thread.label, n: th.messageCount, container: m.container }};
}};
console.log(JSON.stringify({{ live: out({json.dumps(live)}), done: out({json.dumps(done)}) }}));
""")
    live, done = res["live"], res["done"]
    assert live["past"] == ["planner", "th"] and live["future"] == [], "an active thread is in the story, not under Planned"
    assert live["ts"] == 10 and live["st"] == "running" and live["role"] == ""
    assert live["container"]["name"] == "Branch"
    assert live["container"]["key"] == "th" and "planner" not in json.dumps(live["container"])
    assert "the cache key" in live["title"].lower()  # the explorer's takeaway, rendered as a lead
    assert live["diff"] == {"item": "", "files": "2 files", "added": 7, "deleted": 2}
    assert live["label"] == "1 条消息" and live["n"] == 2   # the timeline counts the branch's cards: the explorer's report
    assert done["st"] == "done" and "Cache key fixed" in done["title"] and done["outcome"] == "pass"
    assert done["n"] == 2, "the close REPORT is no synthetic extra message"


def test_thread_waits_when_its_worker_is_ready_to_retry():
    task = _thread_root_task(child_state="ready", root_state="waiting")
    task["runs"][-1].update(finished_at=30, outcome="error", active=False)
    res = _run_node(f"""
const t = {json.dumps(task)};
const card = renderStoryBlock(t, storyItems(t).byKey.th).model;
console.log(JSON.stringify([card.running, card.tag, card.thread && card.thread.busy]));
""")
    assert res == [False, "waiting", ""]


def test_legacy_planner_wake_reports_remain_on_the_original_item():
    entries = [_msg(1, action="ITEM", key="planner", title="planner", role="planner", author="human"),
               _msg(2, action="WAKE", item="planner", author="blast", why="idle"),
               _msg(3, action="REPORT", item="planner", author="claude-planner", summary=S("added fix")),
               _msg(5, action="WAKE", item="planner", author="blast", why="route_stop"),
               _msg(6, action="REPORT", item="planner", author="claude-planner", summary=S("holding: waiting on deploy")),
               _msg(7, action="WAKE", item="planner", author="blast", why="route_stop"),
               _msg(8, action="RETRY", item="fix", author="claude-planner"),
               _msg(9, action="REPORT", item="planner", author="claude-planner", summary=S("retried fix")),
               _msg(10, action="WAKE", item="planner", author="blast", why="idle"),
               _msg(11, action="REPORT", item="planner", author="claude-planner", summary=S("all done"), close=True),
               _msg(12, action="HUMAN_REPLY", item="planner", author="Chuan", summary=S("why?")),
               _msg(13, action="REPORT", item="planner", author="claude-planner", summary=S("because"))]
    items = [{"key": "planner", "role": "planner", "title": "planner", "state": "done", "after": []},
             {"key": "fix", "role": "implementer", "title": "Fix", "state": "done", "after": [], "by": "planner", "added_at": 2.5}]
    t = {"id": "t1", "run": "running", "events": [], "runs": [], "turns": [{"entries": entries}], "items": items}
    res = _run_node(f"""
const s = storyItems({json.dumps(t)});
console.log(JSON.stringify(s.byKey.planner.entries.filter(e => e.action === 'REPORT').map(e => e.summary.title)));
""")
    assert res == ["added fix", "holding: waiting on deploy", "retried fix", "all done", "because"]


def test_a_row_verdict_falls_back_to_the_recommendation():
    res = _run_node("""
const it = values => ({ key: 'k', role: 'explorer', state: 'done', form: { fields: [], values } });
console.log(JSON.stringify([rowVerdict(it({ recommendation: 'rework' })), rowVerdict(it({ recommendation: 'proceed' })),
  rowVerdict(it({ verdict: 'fail', recommendation: 'proceed' })), rowVerdict(it({})),
  rowVerdict({ key: 'r', role: null, thread_verdict: 'pass' })]));
""")
    assert res[0] == {"k": "recommendation", "v": "rework", "tone": "warn", "icon": "!"}
    assert res[1]["tone"] == "pass" and res[2]["k"] == "verdict" and res[2]["tone"] == "fail"
    assert res[3] is None and res[4]["v"] == "pass"


def test_planner_cards_and_input_labels_number_turns_like_the_thread():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = PRELUDE + """
const ev = (seq, action, x) => ({ id: 't1#' + seq, seq, kind: 'event', action, item: 'planner', timestamp: 1000 + seq * 60, ...x });
const msg = (seq, action, x) => ({ id: 't1.' + seq, seq, kind: 'msg', action, item: 'planner', timestamp: 1000 + seq * 60, ...x });
const said = msg(1, 'HUMAN_REPLY'), report = msg(3, 'REPORT'), next = msg(7, 'HUMAN_REPLY'), later = msg(11, 'HUMAN_REPLY');
const task = { id: 't1', items: [{ key: 'planner', role: 'planner' }], turns: [{ entries: [said, report, next, later] }], events: [
  ev(2, 'AGENT_STARTED', { prompt_ref: 'refs/t1/p-1.md' }), ev(4, 'AGENT_FINISHED', { started: 't1#2', outcome: 'ok' }),
  ev(5, 'AGENT_STARTED', { prompt_ref: 'refs/t1/c-1.md', work: { kind: 'comment' } }), ev(6, 'AGENT_FINISHED', { started: 't1#5' }),
  ev(8, 'AGENT_STARTED', { prompt_ref: 'refs/t1/p-2.md' }) ] };
console.log(JSON.stringify({
  turns: [said, report, next, later].map(e => turnOfEntry(task, 'planner', e)),
  notes: inputContext(task, 'planner').filter(c => c.kind === 'prompt').map(c => c.note),
  picked: [1, 2].map(turn => inputContext(task, 'planner', { turn }).filter(c => c.kind === 'prompt').map(c => c.path)),
}));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"},
                                    capture_output=True, text=True, check=True).stdout)
    assert res["turns"] == [1, 1, 2, None]
    assert [n.split(" · ")[0] for n in res["notes"]] == ["turn 2", "comment", "turn 1"]
    assert res["picked"] == [["refs/t1/p-1.md"], ["refs/t1/p-2.md"]]
    assert all(re.search(r"\d:\d\d", n) for n in res["notes"])


def test_only_a_field_a_person_fills_makes_a_human_item_a_form_card():
    res = _run_node(f"""
const t = {json.dumps(_card_task())};
const it = itemByKey(t, 'q'), th = itemThread(t, 'q');
const label = (fields) => composerModel(t, {{ ...it, form: fields && {{ fields }} }}, th).buttons.slice(-1)[0].label;
console.log(JSON.stringify([
  label(null), label([]),
  label([{{ name: 'lang' }}]), label([{{ name: 'lang', fill: 'input', value: 'zh' }}]),
  label([{{ name: 'topic', fill: 'input', value: 'x' }}]),
  label([{{ name: 'port', fill: 'person' }}]), label([{{ name: 'lang' }}, {{ name: 'a' }}]),
]));
""")
    assert res == ["回复"] * 5 + ["评论"] * 2


def test_halted_item_reads_the_schemas_halt_on():
    res = _run_node("""
const it = (fields, values) => ({ key: 'k', state: 'done', form: { fields, values } });
const risk = [{ name: 'risk', type: 'choice', halt_on: ['critical'] }, { name: 'verdict', type: 'text' }];
console.log(JSON.stringify([isHaltedItem(it(risk, { risk: 'Critical' })), isHaltedItem(it(risk, { risk: 'low' })),
  isHaltedItem(it(risk, { verdict: 'fail' })), isHaltedItem(it([], { verdict: 'fail' })),
  isHaltedItem(it([], { recommendation: 'stop' })), isHaltedItem({ key: 'k', state: 'done' })]));
""")
    assert res == [True, False, False, True, True, False]


def test_close_asks_the_planner_only_when_one_can_answer():
    """The page's resolveTaskFromDock: a running directed task messages the planner; every other one (and
    Close without summary) resolves directly and never messages, which would put a planner back on duty."""
    html = ui_html().decode()
    start = html.index("    function resolveTaskFromDock(")
    fn = html[start:html.index("    // A composer button:", start)]
    res = _node_json(fn + r"""
const base = { id: 't1', run: 'running', director: null, scheduler: true, max_cost_usd: 5, items: [], turns: [], events: [], runs: [] };
const cases = { planner: {}, noCap: { max_cost_usd: null }, none: { director: 'none' }, paused: { run: 'paused' },
  draft: { run: 'draft' }, spent: { runs: [{ cost_usd: 3 }, { cost_usd: 2 }] }, flow: { flow: 'f' }, noScheduler: { scheduler: false } };
globalThis.currentProjectId = 'p';
globalThis.loadLiveState = () => {};
const out = {}, toasts = [];
globalThis.showToast = (m) => toasts.push(m);
let calls = [];
globalThis.fetch = (url, o) => { calls.push([url, JSON.parse(o.body)]); return Promise.resolve({ ok: true, json: () => Promise.resolve({}) }); };
for (const [name, over] of Object.entries(cases)) {
  globalThis.TASKS_DATA = [{ ...base, ...over }];
  calls = [];
  await resolveTaskFromDock('t1');
  out[name] = calls;
}
globalThis.TASKS_DATA = [base];
calls = [];
await resolveTaskFromDock('t1', true);
out.forced = calls;
console.log(JSON.stringify({ out, toasts }));
""")
    out = res["out"]
    for name in ("planner", "noCap"):
        [(url, body)] = out[name]
        assert url == "/api/tasks/message" and body["side"] == "close"
        assert body["text"]["title"] == "Close this task as RESOLVED"
        assert "blast:close-summary" in " ".join(body["text"]["points"])
        assert all(len(p) <= 300 for p in body["text"]["points"])
    for name in ("none", "paused", "draft", "spent", "flow", "noScheduler", "forced"):
        [(url, body)] = out[name]
        assert url == "/api/tasks/resolve" and body["summary"] == "Closed from the dashboard", name
    assert "without a whole-task summary" in res["toasts"][-1]


def test_result_card_shows_the_director_for_both_a_close_report_and_a_direct_resolve():
    res = _node_json(r"""
const e = (seq, action, o) => ({ id: 't1.' + seq, seq, timestamp: seq, kind: 'msg', action, ...o });
const S = title => ({ title, points: [] });
const items = [{ key: 'planner', role: 'planner', state: 'done' }, { key: 'impl', role: 'implementer', state: 'done' }];
const work = e(1, 'REPORT', { item: 'impl', author: 'claude-implementer', summary: S('Last step only.') });
const task = (entries, o) => ({ id: 't1', run: 'closed', outcome: 'RESOLVED', items, turns: [{ entries }], events: [], runs: [], ...o });
const close = e(3, 'REPORT', { item: 'planner', close: true, author: 'claude-planner', summary: S('Whole task shipped.') });
const closed = task([work, close, e(4, 'RESOLVE_TASK', { outcome: 'RESOLVED', summary: S('Whole task shipped.'),
  refs: [{ type: 'record', value: 't1.3' }] })]);
const plain = task([work, e(4, 'RESOLVE_TASK', { outcome: 'RESOLVED', author: 'human', summary: S('Done.') })]);
const said = task([work, e(3, 'REPORT', { item: 'planner', author: 'claude-planner', summary: S('Final word.') }),
  e(4, 'RESOLVE_TASK', { outcome: 'RESOLVED', summary: S('Closed from the dashboard') })]);
const m = t => renderResultCard(t, storyItems(t), null).out.model;
console.log(JSON.stringify({ title: m(closed).title, tag: m(closed).tag, name: m(closed).speaker.name,
  plainTag: m(plain).tag, plainName: m(plain).speaker.name, saidTag: m(said).tag }));
""")
    assert res["title"] == "Whole task shipped." and res["tag"] == "Resolved" and res["name"] == "planner"
    assert res["plainName"] == "planner" and res["plainTag"] == "Resolved" and res["saidTag"] == "Resolved"


def test_dashboard_one_column_rules_for_phones():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = PRELUDE + """
const base = { windowWidth: 360, sidebarOpen: true, panelOpen: true, overlay: false, panelAutoClosed: false, sidebarAutoCollapsed: false, prefWidth: 420 };
const at = (o, who) => planLayout({...base, ...o}, who || 'resize');
console.log(JSON.stringify({
  phone: [360, 390, 760, 761].map(isPhone),
  page: ['', '#', '#t1', '#t1/ask', '#?view=inbox'].map(phonePage),
  boot: at({}),
  opened: at({ panelAutoClosed: true }, 'user-panel'),
  kept: at({ overlay: true }),
  wide: at({ windowWidth: 1280, panelOpen: false, panelAutoClosed: true }),
}));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert res["phone"] == [True, True, True, False]
    assert res["page"] == ["list", "list", "detail", "detail", "detail"]
    # the panel starts closed on a phone, the wide layout's sidebar flag is left alone
    assert res["boot"]["panelOpen"] is False and res["boot"]["panelAutoClosed"] is True and res["boot"]["sidebarOpen"] is True
    # opened by the user it floats, and stays through a resize (the soft keyboard)
    assert res["opened"]["panelOpen"] and res["opened"]["overlay"] and res["opened"]["panelWidth"] == 312
    assert res["kept"]["panelOpen"] and res["kept"]["overlay"]
    assert res["wide"]["panelOpen"] and not res["wide"]["overlay"]  # back when the window widens


def test_dashboard_phone_height_follows_the_visual_viewport():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = PRELUDE + """
console.log(JSON.stringify([
  visibleHeight(360, { height: 400, scale: 1 }),
  visibleHeight(1280, { height: 400, scale: 1 }),
  visibleHeight(360, { height: 400, scale: 2 }),
  visibleHeight(360, undefined),
  SHORT_HEIGHT,
]));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert res == [400, None, None, None, 520]
