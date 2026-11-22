// What the board's data means: a task's entries and events in order, its work items, runs and
// story, and the facts the thread shows about them. Pure functions of the data the server sends.

import { statusLabel } from './format.js';
import { escapeHtml } from './text.js';

// The search box finds tasks the way `blast bb show` does (match_task in
// blast/core/common.py): an id (t12 or hand-written), a number (12, #12, t12), else every word of the query in the title. A filter
// shows all matches, so several title matches are simply listed.
export function taskMatchesSearch(t, search) {
  const q = search.trim();
  if (!q) return true;
  const num = q.match(/^(?:#|t)?(\d+)$/);
  if (num) return t.number === parseInt(num[1], 10) || t.id.toLowerCase() === q;
  if (t.id.toLowerCase().includes(q)) return true;
  const title = (t.title || '').toLowerCase();
  return q.split(/\s+/).every(function(w) { return title.includes(w); });
}

// When a task last moved: its newest entry's timestamp
export function taskLastActivity(t) {
  if (t._last === undefined) {
    t._last = 0;
    timelineOf(t).forEach(function(e) {
      if (typeof e.timestamp === 'number' && e.timestamp > t._last) t._last = e.timestamp;
    });
  }
  return t._last;
}

export function sortTasksByActivity(tasks) {
  return tasks
    .map(function(t, i) { return { t: t, i: i, last: taskLastActivity(t) }; })
    .sort(function(a, b) { return (b.last - a.last) || (b.i - a.i); })  // ties: later-declared first
    .map(function(x) { return x.t; });
}

// ---- Item tasks: tasks with work items or auto/manual/fixed tasks (docs/design/work-items.md) --
export function isAutoParent(t) { return !!t.auto && !t.parent; }

export function isPlanTask(t) { return isAutoParent(t) || itemsOf(t).length > 0 || t.kind === 'manual' || t.kind === 'fixed'; }

// A task's messages (what agents and people said), in board order
export function entriesOf(t) {
  var out = [];
  t.turns.forEach(function(tn) { tn.entries.forEach(function(e) { out.push(e); }); });
  return out.sort(function(a, b) { return (a.seq || 0) - (b.seq || 0); });
}

// A task's events (task created/updated, agent runs), in board order
export function eventsOf(t) { return t.events || []; }

export function isRunEvent(e) { return e.action === 'AGENT_STARTED' || e.action === 'AGENT_FINISHED'; }

// Messages and the events worth a line (runs show as their own cards), in board order
export function timelineOf(t) {
  return entriesOf(t).concat(eventsOf(t).filter(function(e) { return !isRunEvent(e); }))
    .sort(function(a, b) { return (a.seq || 0) - (b.seq || 0); });
}

// Work items, replayed by the server (blast/dashboard.py items_view): key, title, role, after,
// group, state (done | dropped | blocked | running | ready | waiting), waits_for, result
export function itemsOf(t) { return t.items || []; }

export function workItemsOf(t) {
  var all = itemsOf(t), w = all.filter(function(i) { return i.role !== 'planner' && i.state !== 'dropped'; });
  return w.length ? w : all;
}

export function countItems(its, state) { return its.filter(function(i) { return i.state === state; }).length; }

export function itemByKey(t, key) { return itemsOf(t).find(function(i) { return i.key === key; }) || null; }

export function itemStateKey(it) { return it.waits_for ? 'you' : it.state; }

export function planRuns(task) {
  var out = [];
  (task.runs || []).forEach(function(r) { out.push({ run: r, task: task }); });
  return out;
}

export function activePlanRuns(task) { return planRuns(task).filter(function(x) { return x.run.active; }); }

export function planCost(task) {
  return planRuns(task).reduce(function(sum, x) { return sum + (typeof x.run.cost_usd === 'number' ? x.run.cost_usd : 0); }, 0);
}

// The model a run actually used (what Claude Code reports), else the one it was asked for
export function runModelName(run) {
  var m = (run.models && Object.keys(run.models)[0]) || run.model || '';
  return String(m).replace(/^claude-/, '');
}

// The model of the run that wrote ``entry`` on ``owner``: the run whose span holds its timestamp
export function entryModel(owner, entry) {
  var ts = entry.timestamp, hit = null;
  if (typeof ts !== 'number') return '';
  (owner.runs || []).forEach(function(r) {
    if (typeof r.started_at === 'number' && r.started_at <= ts + 0.5 && (!r.finished_at || ts <= r.finished_at + 0.5)) hit = r;
  });
  return hit ? runModelName(hit) : '';
}

// `explorer[sonnet-5-5]`: the role and the model Claude Code actually ran
export function runWho(run) {
  var m = runModelName(run);
  return escapeHtml(run.role || run.author || 'agent') + (m ? '<span style="color: var(--text-faint)">[' + escapeHtml(m) + ']</span>' : '');
}

export function planItems(task) {
  var items = [], n = 0;
  var src = null;  // entries all live on the task itself
  entriesOf(task).forEach(function(e) {
    items.push({ ts: e.timestamp || 0, n: n++, kind: 'entry', e: e, src: src });
  });
  (task.runs || []).forEach(function(r) {
    if (r.active || !r.finished_at) return;
    items.push({ ts: r.finished_at, n: n++, kind: 'run', run: r, src: src });
  });
  items.sort(function(a, b) { return (a.ts - b.ts) || (a.n - b.n); });
  return items;
}

// An ASK / YIELD folds too: they belong to their item (a run's question or delegation, or one written outside a run)
export const FOLDED = { REPORT: 1, BLOCKED: 1, HUMAN_REPLY: 1, APPROVE: 1, RESOLVE: 1, RETRY: 1, ASK: 1, YIELD: 1 };

export const QUIET = { DROP: 1, HOLD: 1, RELEASE: 1 };

export function storyState(it) {
  var s = itemStateKey(it);
  return s === 'waiting' || s === 'ready' ? 'planned' : s;
}

// Where a question item hangs as a subthread: 'msg:<id>' for the message it is under (``under``), or
// 'item:<key>' for the director item whose report raised it when that report is folded into its block.
// null: it is not a subthread and stays a block of its own.
export function subthreadOf(task, it) {
  if (!it || !it.under) return null;
  var e = entriesOf(task).find(function(x) { return x.id === it.under; });
  if (e && !FOLDED[e.action] && e.action !== 'ITEM' && e.kind !== 'event') return 'msg:' + e.id;
  if (it.by && itemByKey(task, it.by)) return 'item:' + it.by;
  return null;
}

// A comment turn (work.kind 'comment'): the agent answers a person's comment in the item's thread. It is not
// an attempt at the item; the thread line counts it as a reply.
export function isCommentRun(r, startWork) {
  var w = (r && r.work) || (startWork && r && startWork[r.started]) || null;
  return !!(w && w.kind === 'comment');
}

export function storyItems(task) {
  var byKey = {}, used = {}, past = [], future = [], nested = {}, embedded = {}, n = 0;
  // turns: the item's comment turns; they own the entries they write but are no attempt and date nothing
  itemsOf(task).forEach(function(it) { byKey[it.key] = { kind: 'block', it: it, runs: [], turns: [], entries: [], embedded: [] }; });
  var runs = (task.runs || []).slice().sort(function(a, b) { return (a.started_at || 0) - (b.started_at || 0); });
  var within = function(r, e) {
    var ts = e.timestamp || 0;
    return e.author === r.author && ts >= (r.started_at || 0) - 1 && ts <= (r.finished_at ? r.finished_at + 1 : Infinity);
  };
  var cards = [], startItem = {}, startWork = {};  // a server older than run.item / run.work: read AGENT_STARTED
  eventsOf(task).forEach(function(e) {
    if (e.action !== 'AGENT_STARTED') return;
    if (e.item) startItem[e.id] = e.item;
    if (e.work) startWork[e.id] = e.work;
  });
  runs.forEach(function(r) {
    var key = r.item || startItem[r.started];
    var b = key && byKey[key];
    if (b && isCommentRun(r, startWork)) b.turns.push(r);
    else if (b) b.runs.push(r);
    else cards.push({ kind: 'card', ts: r.started_at || 0, run: r, owner: task, rows: [] });
  });
  entriesOf(task).forEach(function(e) {
    if (e.action === 'ITEM') { used[e.id] = 1; return; }
    var b = typeof e.item === 'string' && byKey[e.item];
    if (b && FOLDED[e.action]) { b.entries.push(e); used[e.id] = 1; return; }
    var owner = null;
    Object.keys(byKey).some(function(k) {
      return byKey[k].runs.concat(byKey[k].turns).some(function(r) { if (within(r, e)) { owner = byKey[k]; return true; } });
    });
    if (owner) { owner.entries.push(e); used[e.id] = 1; return; }
    cards.some(function(c) { if (within(c.run, e)) { c.rows.push({ e: e, t: task }); used[e.id] = 1; return true; } });
  });
  var topAncestor = function(key) {
    var cur = byKey[key] && byKey[key].it, anc = null, steps = 0;
    while (cur && cur.parent && byKey[cur.parent] && cur.parent !== cur.key && steps++ < 50) {
      anc = cur.parent;
      cur = byKey[anc].it;
    }
    return anc;
  };
  Object.keys(byKey).forEach(function(k) {
    var b = byKey[k], st = storyState(b.it);
    var blk = currentBlock(b.entries), retry = lastOf(b.entries, 'RETRY');
    var retriedAfterLastRun = false;
    if (b.runs.length) {
      var allRuns = b.runs, allEntries = b.entries;
      b.firstStart = allRuns[0].started_at || 0;   // the block sits, and shows its time, at its first run
      var lastRun = allRuns[allRuns.length - 1];
      retriedAfterLastRun = st === 'planned' && retry && (retry.timestamp || 0) >= (lastRun.started_at || 0);
      var priorCount = retriedAfterLastRun ? allRuns.length : Math.max(0, allRuns.length - 1);
      for (var i = 0; i < priorCount; i++) {
        var pr = allRuns[i];
        var fromTs = i === 0 ? 0 : (pr.started_at || 0) - 1;
        var toTs = (i + 1 < allRuns.length) ? (allRuns[i + 1].started_at || Infinity) - 0.001 : Infinity;
        var pEntries = allEntries.filter(function(e) {
          var ets = e.timestamp || 0;
          if (e.author === 'blast' && e.action === 'BLOCKED' && ets < (pr.started_at || 0)) return false;
          return ets >= fromTs && ets <= toTs;
        });
        // earlier attempts live in the item's thread (each run is a turn there with what it hit); the main
        // timeline keeps one block per item and only notes the attempt number
        b.priorEntries = (b.priorEntries || []).concat(pEntries);
      }
      if (priorCount > 0) {
        b.attempt = priorCount + 1;
        b.runs = allRuns.slice(priorCount);
        var curStart = b.runs[0] ? (b.runs[0].started_at || 0) - 0.001 : ((retry && retry.timestamp) || Infinity);
        b.entries = allEntries.filter(function(e) { return (e.timestamp || 0) >= curStart; });
      }
      if (!retriedAfterLastRun) b.ts = b.firstStart;
    } else if (b.entries.length) {
      // what it said with no run of its own (a report or question written outside a run) dates it; else a
      // person answered or blocked it
      var said = b.entries.filter(function(e) { return e.action === 'REPORT' || e.action === 'BLOCKED' || e.action === 'ASK'; })[0];
      b.ts = (said || b.entries[b.entries.length - 1]).timestamp || 0;
    }
    // A yielded child item belongs to its parent's subthread (not the top-level main stream). If it currently
    // needs human attention (open human question/approval or active blocked child), embed it inside its
    // top-level ancestor's card until resolved.
    var rootKey = topAncestor(k);
    if (rootKey) {
      if (st === 'you' || (st === 'blocked' && b.it.state !== 'dropped')) {
        (embedded[rootKey] = embedded[rootKey] || []).push(b);
      }
      return;
    }
    // Legacy boards: a question under a message hangs after that message via `under`
    var parent = subthreadOf(task, b.it);
    if (parent) { (nested[parent] = nested[parent] || []).push(b); return; }
    if (b.runs.length) {
      if (retriedAfterLastRun) { future.push(b); return; }
    } else if (st === 'planned' || st === 'you') { future.push(b); return; }
    else if (st === 'dropped' && !blk) return;  // dropped before it ran: the DROP line says so
    else if (!b.entries.length) { future.push(b); return; }
    past.push(b);
  });
  Object.keys(embedded).forEach(function(k) { if (byKey[k]) byKey[k].embedded = embedded[k]; });
  cards.forEach(function(c) { past.push(c); });
  timelineOf(task).forEach(function(e) {
    if (used[e.id] || e.action === 'TASK_CREATED') return;
    past.push({ kind: QUIET[e.action] ? 'quiet' : 'entry', ts: e.timestamp || 0, e: e });
  });
  past.forEach(function(x) { x.n = n++; });
  past.sort(function(a, b) { return (a.ts - b.ts) || (a.n - b.n); });
  return { past: past, future: future, nested: nested, byKey: byKey };  // future stays in board order
}

// The item's BLOCKED that still holds: the last one, unless a RETRY or an accepting reply came after it
// (a reply clears a block: docs/design/item-threads.md).
export function currentBlock(entries) {
  var blk = lastOf(entries, 'BLOCKED');
  if (!blk) return null;
  var at = blk.seq || blk.timestamp || 0;
  var cleared = entries.some(function(e) {
    return (e.action === 'RETRY' || (e.action === 'HUMAN_REPLY' && !e.reject && !e.agent)) && (e.seq || e.timestamp || 0) > at;
  });
  return cleared ? null : blk;
}

export function lastOf(list, action) {
  for (var i = list.length - 1; i >= 0; i--) if (!action || list[i].action === action) return list[i];
  return null;
}

// A person's actions on an item, by state: an answer box (human item), Approve / Reject
// (waiting for approval), Reply / Drop (blocked: a reply clears the block and resumes the session;
// the dashboard no longer writes RETRY). POST /api/items/<action>.
export function itemActions(it) {
  // a question for a person: talk it over (reply), close it when it is good (resolve), or refuse it
  // an item that waits for a person is a thread root: Reply is a comment, Resolve closes it with a note
  if (it.waits_for === 'answer' || it.waits_for === 'approval') return ['reply', 'resolve', 'reject'];
  if (it.state === 'blocked') return ['reply', 'drop'];
  return [];
}

export function itemActionBody(action, text) {
  text = (text || '').trim();
  if (action === 'reply') return text ? { summary: text } : null;
  if (action === 'reject') return text ? { reason: text } : null;
  if (action === 'drop') return { reason: text || 'dropped from the dashboard' };
  if (action === 'retry') return text ? { note: text } : {};
  return {};
}

// Files an entry touches: refs it cites, plus files it says it modified.
export function entryFiles(entry) {
  var out = [], seen = {};
  function add(path, modified) {
    if (typeof path !== 'string' || !path) return;
    if (seen[path]) { if (modified) seen[path].modified = true; return; }
    seen[path] = { path: path, modified: !!modified };
    out.push(seen[path]);
  }
  [].concat(entry.files_modified || [], entry.changed_files || []).forEach(function(f) {
    add(typeof f === 'object' && f ? f.path : f, true);
  });
    if (!['PROPOSE', 'SPIKE_RESULT', 'CRITIQUE'].includes(entry.action)
      && entry.data && typeof entry.data.file === 'string') add(entry.data.file, true);
  (entry.refs || []).forEach(function(r) {
    if (typeof r === 'string' && (r.includes('/') || /\.[a-z0-9]+$/i.test(r))) add(r, false);
  });
  return out;
}

// What kind of message an entry is, as a word and a colored tick
export function entryKind(entry) {
  var a = entry.action || '';
  if (a === 'PROPOSE') {
    var links = entry.links || [];
    var refines = links.some(function(link) { return link.relation === 'refines'; }) || (!links.length && entry.parent_id);
    return { label: refines ? 'revised proposal' : 'proposal', tick: 'var(--accent-blue)' };
  }
  if (a === 'SPIKE_RESULT') return { label: 'spike result', tick: 'var(--accent-purple)' };
  if (a === 'CRITIQUE') {
    var ct = String(entry.critique_type || '').toUpperCase();
    if (ct === 'ENDORSEMENT') return { label: 'endorsement', tick: 'var(--accent-green)' };
    if (ct === 'CHALLENGE') return { label: 'challenge', tick: 'var(--accent-amber)' };
    return { label: 'critique', tick: 'var(--accent-amber)' };
  }
  if (a === 'REPORT') return { label: 'report', tick: 'var(--accent-green)' };
  if (a === 'BLOCKED') return { label: '✕ blocked', tick: 'var(--accent-amber)' };
  if (a === 'HUMAN_REPLY') return { label: 'reply', tick: 'var(--accent-blue)' };
  if (a === 'RESOLVE_TASK') {
    var st = entry.status || 'RESOLVED';
    return { label: 'closed · ' + statusLabel(st).toLowerCase(),
             tick: st === 'RESOLVED' ? 'var(--accent-green)' : st === 'BUDGET_LIMITED' ? 'var(--accent-amber)' : 'var(--text-faint)' };
  }
  return { label: a.toLowerCase().replace(/_/g, ' ') || 'entry', tick: '' };
}

// Rules that force a STOP without the question being answered
export const FORCED_STOPS = { BUDGET_EXHAUSTED: 'budget exhausted', STAGNATION: 'stagnated' };

// "tags a, b · budget 5 turns" for a TASK_UPDATED event
// One changed value as words: a merge as "blast/t34 (2172036)", lists comma-joined, other objects key=value
function changeValue(k, v) {
  if (v == null) return 'none';
  if (Array.isArray(v)) return v.map(function(x) { return changeValue(k, x); }).join(', ') || 'none';
  if (typeof v !== 'object') return String(v);
  if (k === 'merge' || v.commit || v.branch) {
    var sha = v.commit ? String(v.commit).slice(0, 7) : '';
    return v.branch ? v.branch + (sha ? ' (' + sha + ')' : '') : sha || 'none';
  }
  var parts = Object.keys(v).filter(function(x) { return v[x] != null && v[x] !== ''; })
    .map(function(x) { return x + '=' + (typeof v[x] === 'object' ? JSON.stringify(v[x]) : String(v[x])); });
  return parts.join(', ') || 'none';
}

export function changeText(entry) {
  var c = entry.changes || {};
  return Object.keys(c).filter(function(k) { return k !== 'status'; }).map(function(k) {
    var v = c[k];
    if (k === 'budget_max_turns') return 'budget ' + v + (v === 1 ? ' turn' : ' turns');
    return k.replace(/_/g, ' ') + ' ' + changeValue(k, v);
  }).join(' · ');
}
