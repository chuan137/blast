// What the board's data means: a task's entries and events in order, its work items, runs and
// story, and the facts the thread shows about them. Pure functions of the data the server sends.

import { isDirector } from './fleet.js';
import { legacyHalts } from './legacy-fields.js';
import { statusLabel } from './format.js';
import { escapeHtml, hasRef, summaryTitle } from './text.js';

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

// When a task started: its first move to running (TASK_UPDATED run=running) or first run, else its
// creation (TASK_CREATED) so a draft sorts by when it was declared
export function taskStartTime(t) {
  var ev = eventsOf(t), start = 0, created = 0;
  function earlier(cur, ts) { return cur === 0 || ts < cur ? ts : cur; }
  ev.forEach(function(e) {
    if (typeof e.timestamp !== 'number') return;
    if (e.action === 'TASK_CREATED') created = earlier(created, e.timestamp);
    else if (e.action === 'TASK_UPDATED') {
      var r = (e.changes || {}).run;
      if (r && typeof r === 'object') r = r.to;
      if (r === 'running') start = earlier(start, e.timestamp);
    }
  });
  (t.runs || []).forEach(function(r) { if (typeof r.started_at === 'number') start = earlier(start, r.started_at); });
  return start || created || 0;
}

// When a task ended: its newest RESOLVE_TASK, else its last activity
export function taskEndTime(t) {
  var end = 0;
  entriesOf(t).forEach(function(e) {
    if (e.action === 'RESOLVE_TASK' && typeof e.timestamp === 'number' && e.timestamp > end) end = e.timestamp;
  });
  return end || taskLastActivity(t);
}

// Sidebar order: open tasks first (newest start first), then closed ones (newest end first)
export function sortTasksByActivity(tasks) {
  return tasks
    .map(function(t, i) {
      var closed = t.run === 'closed';
      return { t: t, i: i, closed: closed, key: closed ? taskEndTime(t) : taskStartTime(t) };
    })
    .sort(function(a, b) {
      return (a.closed - b.closed) || (b.key - a.key) || (b.i - a.i);  // ties: later-declared first
    })
    .map(function(x) { return x.t; });
}

// ---- Item tasks: tasks with work items or auto/manual/fixed tasks (docs/design/work-items.md) --
export function isAutoParent(t) { return (t.run === 'running' || t.run === 'paused') && !t.parent; }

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
  var all = itemsOf(t), w = all.filter(function(i) { return !isDirector(i.role, t) && i.state !== 'dropped'; });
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

// A YIELD folds too: it belongs to its item (a run's delegation, or one written outside a run)
export const FOLDED = { REPORT: 1, BLOCKED: 1, HUMAN_REPLY: 1, RETRY: 1, YIELD: 1, DELEGATE: 1 };

export const QUIET = { DROP: 1 };

export function storyState(it) {
  var s = itemStateKey(it);
  return s === 'waiting' || s === 'ready' || s === 'staged' ? 'planned' : s;
}

// Item keys reachable from an item's `next` or `next_chosen` field (string, array, or choice map), excluding 'done'.
export function itemNextTargets(spec) {
  if (!spec) return [];
  var raw = typeof spec === 'string' ? [spec]
    : Array.isArray(spec) ? spec
    : typeof spec === 'object' ? Object.keys(spec).map(function(k) { return spec[k]; }) : [];
  var out = [], seen = {};
  raw.forEach(function(v) {
    (Array.isArray(v) ? v : v ? [v] : []).forEach(function(t) {
      var k = String(t || '').trim();
      if (k && k !== 'done' && !seen[k]) { seen[k] = 1; out.push(k); }
    });
  });
  return out;
}

// Whether a done item's form values halt its route: its schema fields' `halt_on` (compared ignoring case).
// A historical record without a schema keeps the legacy halting values (legacy-fields.js).
function formHalts(form) {
  var vals = (form && form.values) || {}, fields = (form && form.fields) || [];
  if (!fields.length) return legacyHalts(vals);
  return fields.some(function(f) {
    var v = vals[f.name];
    if (v === undefined || v === null) return false;
    var got = String(v).toLowerCase();
    return (f.halt_on || []).some(function(b) { return String(b).toLowerCase() === got; });
  });
}

// Whether an item halted its forward route (blocked, a form value in `halt_on`, or ended without activating its declared `next`).
export function isHaltedItem(it) {
  if (!it) return false;
  if (it.state === 'blocked') return true;
  if (it.state !== 'done') return false;
  if (formHalts(it.form)) return true;
  if (itemNextTargets(it.next).length === 0) return false;
  // next_chosen === 'done' is a deliberate stop, not a halt (items.py is_halted: any non-empty next_chosen)
  var ch = it.next_chosen;
  var chosenRaw = typeof ch === 'string' ? ch.trim() !== '' : Array.isArray(ch) ? ch.length > 0
    : ch && typeof ch === 'object' ? Object.keys(ch).length > 0 : false;
  return !chosenRaw;
}

// Map replanned fix/rework chains to the halted trunk item they branch off (`{ fix1: 'review1', review1b: 'review1' }`),
// so the right timeline nests them as a detour branch under that item instead of appending them after staged later phases.
export function detourParents(task) {
  var its = itemsOf(task).filter(function(i) { return i && !isDirectorItem(i, task) && i.state !== 'dropped'; });
  var idx = {}, byKey = {}, incoming = {};
  its.forEach(function(it, i) { idx[it.key] = i; byKey[it.key] = it; incoming[it.key] = []; });
  its.forEach(function(it) {
    itemNextTargets(it.next).concat(itemNextTargets(it.next_chosen)).forEach(function(t) {
      if (byKey[t] && incoming[t].indexOf(it.key) < 0) incoming[t].push(it.key);
    });
  });
  var entryItem = {}, wakes = [];
  entriesOf(task).forEach(function(e) {
    if (e && e.id && typeof e.item === 'string') entryItem[e.id] = e.item;
    if (e && e.action === 'WAKE') wakes.push(e);
  });
  var detour = {};
  var rootAnchor = function(k) {
    var cur = k, guard = 0;
    while (detour[cur] && guard++ < 20) cur = detour[cur];
    return cur;
  };
  its.forEach(function(c0, i0) {
    if (c0.parent || detour[c0.key]) return;
    // An item already targeted by an earlier item's `next` or depending on an earlier non-halted item is part of the main graph.
    if (incoming[c0.key].some(function(u) { return idx[u] < i0; })) return;
    var earlierDeps = (c0.after || []).filter(function(d) { return byKey[d] && idx[d] < i0; });
    if (earlierDeps.some(function(d) { return !isHaltedItem(byKey[d]); })) return;
    // Collect the connected chain added at/after c0 (`fix1 -> review1b`), stopping where it rejoins earlier items (`phase2`).
    var chain = [], inChain = {}, rejoins = [], q = [c0.key];
    while (q.length) {
      var k = q.shift(), cur = byKey[k];
      if (!cur || cur.parent || inChain[k]) continue;
      if (idx[k] < i0) { if (rejoins.indexOf(k) < 0) rejoins.push(k); continue; }
      inChain[k] = 1;
      chain.push(cur);
      itemNextTargets(cur.next).concat(itemNextTargets(cur.next_chosen)).forEach(function(t) {
        if (!byKey[t]) return;
        if (idx[t] < i0) { if (rejoins.indexOf(t) < 0) rejoins.push(t); }
        else if (!inChain[t]) q.push(t);
      });
      its.forEach(function(other) {
        if (!other.parent && idx[other.key] >= i0 && !inChain[other.key] && (other.after || []).indexOf(k) >= 0) q.push(other.key);
      });
    }
    var anchor = null;
    // 1. Direct `after` on an earlier halted item
    if (earlierDeps.length === 1 && isHaltedItem(byKey[earlierDeps[0]])) anchor = earlierDeps[0];
    // 2. Diamond rejoin: the chain's `next` reconnects to the unreached target (`phase2`) of an earlier halted item (`review1`)
    if (!anchor && rejoins.length) {
      for (var hi = i0 - 1; hi >= 0; hi--) {
        var cand = its[hi];
        if (!cand.parent && isHaltedItem(cand)) {
          var candTargets = itemNextTargets(cand.next);
          if (rejoins.some(function(r) { return candTargets.indexOf(r) >= 0 || ((byKey[r].after || []).indexOf(cand.key) >= 0); })) {
            anchor = cand.key;
            break;
          }
        }
      }
    }
    // 3. Explicit record `ref` citing an earlier halted item's REPORT / BLOCKED
    if (!anchor) {
      chain.some(function(ci) {
        return (ci.refs || []).some(function(r) {
          var owner = r && r.type === 'record' && entryItem[r.value];
          if (owner && byKey[owner] && !byKey[owner].parent && idx[owner] < i0 && isHaltedItem(byKey[owner])) {
            anchor = owner;
            return true;
          }
          return false;
        });
      });
    }
    // 4. Explicit WAKE unblock naming the halted item right before this chain was added
    if (!anchor && typeof c0.added_at === 'number') {
      var wake = wakes.filter(function(w) { return typeof w.timestamp === 'number' && w.timestamp <= c0.added_at; }).pop();
      var title = wake && wake.summary && typeof wake.summary === 'object' ? String(wake.summary.title || '') : '';
      var m = /^Unblock the task:\s*(\S+)/.exec(title);
      var wk = m && m[1].replace(/[,;]+$/, '');
      if (wk && byKey[wk] && !byKey[wk].parent && idx[wk] < i0 && isHaltedItem(byKey[wk])) anchor = wk;
    }
    if (anchor) {
      var root = rootAnchor(anchor);
      chain.forEach(function(ci) { detour[ci.key] = root; });
    }
  });
  return detour;
}

// Order items topologically along `after` + `next` edges (lifting detour rejoin edges to their trunk anchor),
// keeping started work above unstarted work and staged items last among independent roots.
export function logicalItemOrder(task, list, detours) {
  var det = detours || detourParents(task);
  var items = list || [];
  if (items.length <= 1) return items.slice();
  var idx = {}, byKey = {};
  items.forEach(function(it, i) { idx[it.key] = i; byKey[it.key] = it; });
  var repOf = function(k) {
    if (byKey[k] && !det[k]) return k;
    var p = det[k];
    return p && byKey[p] ? p : (byKey[k] ? k : null);
  };
  var adj = {}, indeg = {};
  items.forEach(function(it) { adj[it.key] = []; indeg[it.key] = 0; });
  var addEdge = function(u, v) {
    if (!u || !v || u === v || !adj[u] || indeg[v] === undefined) return;
    if (adj[u].indexOf(v) >= 0) return;
    adj[u].push(v);
    indeg[v]++;
  };
  // Include edges from all task items (so a detour `review1b -> phase2` orders `review1 -> phase2` or `review1b -> phase2` in `future`).
  itemsOf(task).forEach(function(it) {
    if (!it || it.state === 'dropped') return;
    var u = byKey[it.key] ? it.key : repOf(it.key);
    (it.after || []).forEach(function(dep) {
      var d = byKey[dep] ? dep : repOf(dep);
      if (d && u) addEdge(d, u);
    });
    itemNextTargets(it.next).concat(itemNextTargets(it.next_chosen)).forEach(function(nxt) {
      var v = byKey[nxt] ? nxt : repOf(nxt);
      if (u && v) addEdge(u, v);
    });
  });
  var rank = function(it) {
    if (isDirectorItem(it, task)) return 0;
    var st = storyState(it);
    if (st !== 'planned' && st !== 'you') return 0;
    return it.state === 'staged' ? 2 : 1;
  };
  var out = [], used = {};
  while (out.length < items.length) {
    var pick = null;
    for (var i = 0; i < items.length; i++) {
      var cand = items[i];
      if (used[cand.key] || indeg[cand.key] > 0) continue;
      if (!pick || rank(cand) < rank(pick) || (rank(cand) === rank(pick) && idx[cand.key] < idx[pick.key])) pick = cand;
    }
    if (!pick) {
      // Cycle fallback: pick earliest remaining item so nothing is ever dropped
      for (var j = 0; j < items.length; j++) if (!used[items[j].key]) { pick = items[j]; break; }
    }
    used[pick.key] = 1;
    out.push(pick);
    (adj[pick.key] || []).forEach(function(v) { indeg[v]--; });
  }
  return out;
}

// Where a question item hangs as a subthread: 'msg:<id>' for the message it is under (``under``) — including a
// persistent director's REPORT rendered as its own planner-reply — or 'item:<key>' for a legacy director block
// whose report is folded into it. Worker items stay cards of their own (null).
export function subthreadOf(task, it) {
  if (!it || !it.under || it.role !== 'human') return null;
  var e = entriesOf(task).find(function(x) { return x.id === it.under; });
  if (e && !FOLDED[e.action] && e.action !== 'ITEM' && e.kind !== 'event') return 'msg:' + e.id;
  if (e && e.action === 'REPORT' && isDirectorItem(itemByKey(task, e.item), task)) return 'msg:' + e.id;
  var by = it.by && itemByKey(task, it.by);
  if (by && !isDirectorItem(by, task)) return 'item:' + it.by;
  return null;
}

// A comment turn (work.kind 'comment'): the agent answers a person's comment in the item's thread. It is not
// an attempt at the item; the thread line counts it as a reply.
export function isCommentRun(r) {
  return !!(r && r.work && r.work.kind === 'comment');
}

// The task's persistent director item (key = role): its turns are chat lines on the main timeline, not a card
export function isDirectorItem(it, task) {
  return !!it && isDirector(it.role, task) && it.key === it.role;
}

// A role-less thread root (docs/design/branch-routing-and-waterfall.md §2, stage C): structure no agent runs;
// its steps (`parent: <key>`) are its thread.
export function isThreadRoot(it) {
  return !!it && !it.role && !isDirectorItem(it);
}

// The items under `key`: its children, theirs, ... (each once, cycle-safe)
export function descendantsOf(task, key) {
  var kids = {}, out = [], seen = {};
  itemsOf(task).forEach(function(it) {
    if (it.parent && it.parent !== it.key) (kids[it.parent] = kids[it.parent] || []).push(it);
  });
  (function walk(k) {
    (kids[k] || []).forEach(function(c) { if (!seen[c.key]) { seen[c.key] = 1; out.push(c); walk(c.key); } });
  })(key);
  return out;
}

// The step a role-less thread root's card names (its container speaks for no agent): the first running step
// under it, else the first ready one, else the one whose REPORT / BLOCKED is the newest (null: none yet).
export function containerStep(task, it) {
  var steps = descendantsOf(task, it.key).filter(function(d) { return d.role && d.role !== 'human'; });
  var live = steps.filter(function(d) { return d.state === 'running'; })[0] || steps.filter(function(d) { return d.state === 'ready'; })[0];
  if (live) return { key: live.key, role: live.role, active: true };
  var byKey = {};
  steps.forEach(function(d) { byKey[d.key] = d; });
  var last = lastOf(entriesOf(task).filter(function(e) { return (e.action === 'REPORT' || e.action === 'BLOCKED') && byKey[e.item]; }));
  return last ? { key: last.item, role: byKey[last.item].role, active: false } : null;
}

// A thread root reads as its thread: running while a step under it runs or is ready; else its own state
export function threadStoryState(task, it) {
  var st = storyState(it);
  if (!isThreadRoot(it) || st === 'done' || st === 'dropped') return st;
  return descendantsOf(task, it.key).some(function(d) { return d.state === 'running' || d.state === 'ready'; }) ? 'running' : st;
}

// The latest settled takeaway in a thread root's thread: the newest REPORT one of its steps wrote (null: none yet)
export function threadTakeaway(task, it) {
  var keys = {};
  descendantsOf(task, it.key).forEach(function(d) { if (d.role !== 'human') keys[d.key] = 1; });
  return lastOf(entriesOf(task).filter(function(e) { return e.action === 'REPORT' && keys[e.item]; })) || null;
}

// A card a person dropped ("not now"): the DROP entry they wrote for it (not the director's own DROP of a stale card)
export function personDrop(task, key) {
  return lastOf(entriesOf(task).filter(function(e) { return e.action === 'DROP' && e.author === 'human' && (e.keys || []).indexOf(key) >= 0; })) || null;
}

// The thread a key belongs to: its top ancestor (itself when it has none). A director never swallows its children.
export function branchRoot(task, key) {
  var byKey = {};
  itemsOf(task).forEach(function(it) { byKey[it.key] = it; });
  var cur = byKey[key], root = key, steps = 0;
  while (cur && cur.parent && byKey[cur.parent] && cur.parent !== cur.key && steps++ < 50) {
    var p = byKey[cur.parent];
    if (isDirector(p.role, task)) break;   // director (persistent or per-wake) never swallows yielded cards
    root = p.key;
    cur = p;
  }
  return root;
}

// The seq of the first record that tells what a run answers (`work.from`, `card`): Infinity on a board
// without one. What was written before it stays shown as it was.
export function sourcesSince(task) {
  return entriesOf(task).concat(eventsOf(task)).reduce(function(min, r) {
    return r.card || ((r.work || {}).from || []).length ? Math.min(min, r.seq || 0) : min;
  }, Infinity);
}

// The seq `e` is dated by: its turn's AGENT_STARTED when `key` wrote it during a run, else its own
function turnSeq(task, key, e) {
  var seq = e.seq || 0, events = eventsOf(task);
  var start = lastOf(events.filter(function(s) { return s.item === key && (s.seq || 0) <= seq; }), 'AGENT_STARTED');
  var over = start && events.some(function(f) { return f.action === 'AGENT_FINISHED' && f.started === start.id && (f.seq || 0) < seq; });
  return start && !over ? start.seq || 0 : seq;
}

export function storyItems(task) {
  var byKey = {}, used = {}, past = [], future = [], nested = {}, embedded = {}, asks = {}, directors = [], n = 0;
  // turns: the item's comment turns; they own the entries they write but are no attempt and date nothing
  itemsOf(task).forEach(function(it) { byKey[it.key] = { kind: 'block', it: it, runs: [], turns: [], entries: [], embedded: [], asks: [] }; });
  var runs = (task.runs || []).slice().sort(function(a, b) { return (a.started_at || 0) - (b.started_at || 0); });
  var within = function(r, e) {
    var ts = e.timestamp || 0;
    return e.author === r.author && ts >= (r.started_at || 0) - 1 && ts <= (r.finished_at ? r.finished_at + 1 : Infinity);
  };
  runs.forEach(function(r) {
    var b = r.item && byKey[r.item];
    if (b && isCommentRun(r)) b.turns.push(r);
    else if (b) b.runs.push(r);
  });
  entriesOf(task).forEach(function(e) {
    if (e.action === 'ITEM') { used[e.id] = 1; return; }
    var b = typeof e.item === 'string' && byKey[e.item];
    if (b && (FOLDED[e.action] || (e.action === 'WAKE' && isDirectorItem(b.it, task)))) { b.entries.push(e); used[e.id] = 1; return; }
    var owner = null;
    Object.keys(byKey).some(function(k) {
      return byKey[k].runs.concat(byKey[k].turns).some(function(r) { if (within(r, e)) { owner = byKey[k]; return true; } });
    });
    if (owner) { owner.entries.push(e); used[e.id] = 1; return; }
  });
  Object.keys(byKey).forEach(function(k) {
    var b = byKey[k], st = threadStoryState(task, b.it);
    if (isDirectorItem(b.it, task)) { directors.push(b); return; }
    if (isThreadRoot(b.it) && !b.runs.length) {
      // a thread root runs nothing itself: it sits (and shows its time) at its thread's first run, so an
      // active thread is in the story, not under Planned, and reads as running while a step runs or is ready
      var under = {};
      descendantsOf(task, k).forEach(function(d) { under[d.key] = 1; });
      var first = runs.filter(function(r) { return under[r.item] && !isCommentRun(r); })[0];
      if (first) { b.firstStart = first.started_at || 0; b.threadStart = true; }
      b.st = st;
    }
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
    } else if (b.threadStart) {
      b.ts = b.firstStart;
    } else if (b.entries.length) {
      // what it said with no run of its own (a report or question written outside a run) dates it; else a
      // person answered or blocked it
      var said = b.entries.filter(function(e) { return e.action === 'REPORT' || e.action === 'BLOCKED'; })[0];
      b.ts = (said || b.entries[b.entries.length - 1]).timestamp || 0;
    }
    // A yielded child item belongs to its parent's subthread (not the top-level main stream). The top-level
    // ancestor's card only points at a question there (open, answered, or dropped by a person); an agent step
    // that needs a person (blocked) is embedded in that card.
    var rootKey = branchRoot(task, k);
    if (rootKey !== k) {
      var dropped = b.it.state === 'dropped';
      if (b.it.role === 'human') {
        // the question's card lives only in its subthread; the main line keeps a hint while it waits for a person
        // and drops it once it is answered or dropped (the answer is then an ordinary card in the subthread)
        if (!dropped && st !== 'done' && (st === 'you' || st === 'blocked')) (asks[rootKey] = asks[rootKey] || []).push({ it: b.it, state: 'open' });
      } else if (st === 'you' || (st === 'blocked' && !dropped)) {
        (embedded[rootKey] = embedded[rootKey] || []).push(b);
      }
      return;
    }
    // a question under a message hangs after that message via `under`
    var parent = subthreadOf(task, b.it);
    if (parent) { (nested[parent] = nested[parent] || []).push(b); return; }
    if (b.runs.length) {
      if (retriedAfterLastRun) { future.push(b); return; }
    } else if (b.threadStart) {
      // a started thread stays in the story whatever its root's own state
    } else if (st === 'planned' || st === 'you') { future.push(b); return; }
    else if (st === 'dropped' && !blk) return;  // dropped before it ran: the DROP line says so
    else if (!b.entries.length) { future.push(b); return; }
    past.push(b);
  });
  Object.keys(embedded).forEach(function(k) { if (byKey[k]) byKey[k].embedded = embedded[k]; });
  Object.keys(asks).forEach(function(k) { if (byKey[k]) byKey[k].asks = asks[k]; });
  // The director's turns, chronological: what a person said (planner-msg) and what it answered
  // (planner-reply, with the items it planned since the last reply). Harness WAKEs stay in the log,
  // not in the main chat stream; a planner-reply not answering a person's message is marked `logic`
  // so it hides by default and reveals on P (show-logic). Worker items stay cards of their own.
  var since = sourcesSince(task);
  directors.forEach(function(d) {
    var spawned = itemsOf(task).filter(function(w) { return w.by === d.it.key && !isDirectorItem(w, task); });
    var replies = d.entries.filter(function(e) { return e.action === 'REPORT'; });
    var lastTrigger = null, sinceTs = -Infinity;
    // the RETRY / DROP the director wrote in one turn are folded onto their items; they still make it plumbing
    var plumbing = entriesOf(task).filter(function(x) { return x.action === 'RETRY' || x.action === 'DROP'; });
    d.entries.forEach(function(e) {
      var ts = e.timestamp || 0;
      if (e.action === 'WAKE') { lastTrigger = 'WAKE'; return; }
      if (e.action === 'YIELD' || e.action === 'DELEGATE') return;
      var sourced = turnSeq(task, d.it.key, e) >= since;   // its turn follows the rules for new records
      // the director's progress notes are its thinking: the one activity line shows them while it runs
      if (e.action === 'PROGRESS' && (sourced || d.runs.some(function(r) { return r.active && within(r, e); }))) return;
      if (e.action === 'HUMAN_REPLY') { lastTrigger = 'HUMAN_REPLY'; past.push({ kind: 'planner-msg', ts: ts, e: e, it: d.it }); }
      else if (e.action === 'REPORT') {
        // `under` names the report that planned an item; an ITEM is stamped just after it, so its time would
        // give it to the next report
        var mine = spawned.filter(function(w) {
          if (sourced && w.under) return w.under === e.id;
          var at = w.added_at || 0, next = replies.filter(function(r) { return (r.timestamp || 0) >= at; })[0];
          return next === e;
        }).map(function(w) { return w.key; });
        var retried = plumbing.some(function(x) {
          var xt = x.timestamp || 0;
          return x.author === e.author && xt > sinceTs && xt <= ts;
        });
        // a turn that put agents to work only explains the dispatch, even when a person's message set it off
        var dispatch = sourced && spawned.some(function(w) { return w.role !== 'human' && mine.indexOf(w.key) >= 0; });
        // signal vs plumbing (docs/design/branch-routing-and-waterfall.md §3.4): an answer to a person, a --close
        // and a standalone synthesis / hold note show; a turn that only dispatched, retried or dropped items folds
        // into the logic lines (P), since the item cards already show what it did
        past.push({ kind: 'planner-reply', ts: ts, e: e, it: d.it, spawned: mine,
          logic: !e.close && (dispatch || (lastTrigger !== 'HUMAN_REPLY' && (mine.length > 0 || retried))) });
        lastTrigger = null; sinceTs = ts;
      } else past.push({ kind: 'entry', ts: ts, e: e });
    });
  });
  timelineOf(task).forEach(function(e) {
    if (used[e.id] || e.action === 'TASK_CREATED') return;
    past.push({ kind: QUIET[e.action] ? 'quiet' : 'entry', ts: e.timestamp || 0, e: e });
  });
  past.forEach(function(x) { x.n = n++; });
  past.sort(function(a, b) { return (a.ts - b.ts) || (a.n - b.n); });
  if (future.length > 1) {
    var fOrder = {};
    logicalItemOrder(task, future.map(function(b) { return b.it; })).forEach(function(it, i) { fOrder[it.key] = i; });
    future.sort(function(a, b) { return (fOrder[a.it.key] || 0) - (fOrder[b.it.key] || 0); });
  }
  var story = { past: past, future: future, nested: nested, byKey: byKey, closing: null };  // future follows logical route order
  story.closing = taskClosing(task, story);
  markCovered(task, story);
  return story;
}

// The harness's auto-close lines (blast/harness/handlers.py, dashboard.py): no takeaway of their own
var GENERIC_CLOSE = /^(every route reached done\.?|every item is done or dropped\.?|closed from the dashboard\.?|task resolved as \w+\.?)$/i;

export function isGenericClose(summary) {
  var first = summaryTitle(summary);
  return !first || GENERIC_CLOSE.test(first);
}

// How a closed task ended, the data of its one Result card (null while it is open):
// { resolve: the last RESOLVE_TASK or null, report: the REPORT it shows or null, block: the story block that
// report is the latest of (the card takes its place) or null }.
// report: the close REPORT the resolve names (any role, level or state); else, unless the resolve text says
// something itself, the latest substantive REPORT: not a person's, not routing (a logic item, a planner turn
// that only dispatched).
function taskClosing(task, story) {
  if (task.run !== 'closed') return null;
  var ents = entriesOf(task), resolve = lastOf(ents, 'RESOLVE_TASK');
  var reports = ents.filter(function(e) { return e.action === 'REPORT'; });
  var report = reports.filter(function(e) { return e.close && (!resolve || hasRef(resolve.refs, e.id)); }).pop();
  if (!report && (!resolve || isGenericClose(resolve.summary))) {
    var chat = {};   // the persistent director's replies: whether each is routing only
    story.past.forEach(function(x) { if (x.kind === 'planner-reply') chat[x.e.id] = x.logic; });
    report = reports.filter(function(e) {
      var it = e.item && itemByKey(task, e.item);
      if (!it || it.role === 'human' || it.role === 'logic' || isGenericClose(e.summary)) return false;
      if (e.id in chat) return !chat[e.id];
      return !isDirector(it.role, task) || !!(e.close || it.final);
    }).pop();
  }
  var b = report && report.item ? story.byKey[report.item] : null;
  if (b && (isDirectorItem(b.it, task) || (lastOf(b.entries, 'REPORT') || {}).id !== report.id)) b = null;
  return { resolve: resolve, report: report || null, block: b };
}

// `covered`: a block or line another card already says, so the stream does not draw it again (the questions
// hanging under it still show): what the Result card shows, and a RESOLVE_TASK that only closes a close REPORT.
function markCovered(task, story) {
  var c = story.closing, closes = entriesOf(task).filter(function(e) { return e.action === 'REPORT' && e.close; });
  if (c && c.block) c.block.covered = true;
  story.past.forEach(function(x) {
    var e = x.e;
    if (!e) return;
    if ((c && (e === c.resolve || e === c.report))
        || (x.kind === 'entry' && e.action === 'RESOLVE_TASK' && closes.some(function(r) { return hasRef(e.refs, r.id); }))) x.covered = true;
  });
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

// A person's actions on an item, by state: an answer box (human item), Reply / Drop (blocked: a reply clears the block and resumes the session;
// the dashboard no longer writes RETRY). POST /api/items/<action>.
export function itemActions(it, task) {
  // a question for a person: talk it over (reply), close it when it is good (resolve), or refuse it
  // an item that waits for a person is a thread root: Reply is a comment, Resolve closes it with a note
  if (it.waits_for === 'answer') return ['reply', 'resolve', 'reject'];
  // a blocked planner takes no replies: Retry it (a fresh attempt count) or Drop it
  if (it.state === 'blocked' && isDirector(it.role, task)) return ['retry', 'drop'];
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

// Files an entry touches: the file refs it cites, plus files it says it modified.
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
    if (entry.data && typeof entry.data.file === 'string') add(entry.data.file, true);
  (entry.refs || []).forEach(function(r) {   // typed refs: only a file ref names a file
    if (r && typeof r === 'object' && r.type === 'file') add(r.value, false);
  });
  return out;
}

// What kind of message an entry is, as a word and a colored tick
export function entryKind(entry) {
  var a = entry.action || '';
  if (a === 'REPORT') return { label: 'report', tick: 'var(--accent-green)' };
  if (a === 'BLOCKED') return { label: '✕ blocked', tick: 'var(--accent-amber)' };
  if (a === 'PROGRESS') return { label: 'progress', tick: 'var(--accent-blue)' };
  if (a === 'HUMAN_REPLY') return { label: 'reply', tick: 'var(--accent-blue)' };
  if (a === 'RESOLVE_TASK') {
    var st = entry.outcome || 'RESOLVED';
    return { label: 'closed · ' + statusLabel(st).toLowerCase(),
             tick: st === 'RESOLVED' ? 'var(--accent-green)' : st === 'BUDGET_LIMITED' ? 'var(--accent-amber)' : 'var(--text-faint)' };
  }
  return { label: a.toLowerCase().replace(/_/g, ' ') || 'entry', tick: '' };
}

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
  return Object.keys(c).map(function(k) {
    var v = c[k];
    return k.replace(/_/g, ' ') + ' ' + changeValue(k, v);
  }).join(' · ');
}
