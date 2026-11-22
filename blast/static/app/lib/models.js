// Thread model builders: turn board data into the plain models the stream components draw.
// Pure apart from `fileModel`, which the page owns (it knows the open project) and injects.

import * as B from './board.js';
import * as T from './text.js';
import * as F from './format.js';
import { threadCounts, itemThread, threadArtifacts, composerModel, runResumeCommand, resolveKind } from './thread.js';
import { hasCard, cardOpen } from './cards.js';
const { FOLDED, FORCED_STOPS, activePlanRuns, currentBlock, changeText, countItems, entriesOf, entryFiles, entryKind, itemActions, itemByKey, itemsOf, lastOf, planCost, planItems, runModelName, runWho, storyState, timelineOf, workItemsOf } = B;
const { cleanLead, escapeHtml, renderInline, renderLead, renderRich, splitSummary } = T;
const { fmtClock, fmtFull, plural, relTime, shortAge, statusLabel, statusDot, taskLabel } = F;

let fileModel = (f) => f;
export function setModelHost(host) { if (host.fileModel) fileModel = host.fileModel; }

// ---- The story line: one block per work item, in time order -----------------------------------
// A block holds the item's runs, its REPORT / BLOCKED / reply and the notes its runs wrote.
// Blocks sit where their first run started; items nothing has started yet follow at the end
// as "planned". Harness bookkeeping (ITEM, RETRY, APPROVE) folds into blocks; DROP, HOLD and
// RELEASE are one quiet line. Runs not tied to an item (older boards) keep their agent card.
export var ROLE_HUE = { planner: '#4f7cf5', explorer: '#8b5cf6', implementer: '#2fa36b', reviewer: '#d9528b', human: '#f59e0b' };

// A run not tied to an item: one card with its report (or its last note).
export var ITEM_MARK = { planned: '○', waiting: '○', ready: '◐', you: '!', running: '◐', done: '●', blocked: '✕', dropped: '–' };

export var ICON_NEXT = 'next';

export var ICON_CHECK = 'check';

export var ICON_HALT = 'halt';

export var ICON_PLUS = 'dot';  // a plain board event: a faint dot on the rail

export var ICON_REOPEN = 'reopen';

// One stable color per author, from the accent set; humans stay neutral
export var AVATAR_HUES = ['--accent-blue', '--accent-purple', '--accent-green', '--accent-amber', '--accent-pink', '--accent-cyan'];

// What the task does next, in words ('' when an agent is running and nothing waits for a person).
export function planNext(task) {
  if (task.status !== 'EXPLORING') return '';
  var its = itemsOf(task), you = its.filter(function(i) { return i.waits_for; });
  if (task.held) return 'held: nothing new starts until a person releases the task (' + escapeHtml(task.held) + ')';
  if (you.length) return 'you ' + you.map(function(i) {
    return (i.waits_for === 'answer' ? 'answer ' : 'approve or reject ') + '<b>' + escapeHtml(i.key) + '</b>';
  }).join(', ');
  if ((task.runs || []).some(function(r) { return r.active; })) return '';
  if (task.run === 'idle') {
    var tid = escapeHtml(task.label || task.id || 'TASK');
    return 'not started yet — set Run to Running in the Audit settings, or run <code>blast set ' + tid + ' --run running</code>';
  }
  var ready = its.filter(function(i) { return i.state === 'ready'; });
  if (ready.length) return 'the scheduler starts ' + ready.map(function(i) { return escapeHtml(i.key); }).join(', ');
  if (!its.length) return task.kind === 'manual' ? 'add items with <code>blast bb add</code>' : 'the planner plans the task';
  if (task.idle) return 'the planner decides what comes next (' + escapeHtml(task.idle) + ')';
  return '';
}

// The end of the stream, when no agent is running: what the open task waits for.
export function renderPlanTail(task) {
  if (activePlanRuns(task).length || task.status !== 'EXPLORING') return '';
  var next = planNext(task);
  var items = planItems(task), lastTs = items.length ? items[items.length - 1].ts : 0;
  var untagged = task.run === 'idle';
  var label = (task.waiting_on_person || []).length ? 'Waiting for you' : task.held ? 'Held' : untagged ? 'Not started' : next ? 'Next' : 'Idle';
  return eventRow({
    cls: 'is-live', icon: 'dots', label: label, expandable: false,
    headHtml: next || (lastTs ? '<span data-since="' + lastTs + '" data-prefix="last activity ">last activity ' + relTime(lastTs) + '</span>' : ''),
  });
}

// The filled output fields of a done item (not goal / summary / refs / creator-locked inputs), split into
// short chips (<= 40 chars, one line) and long text folds. null when there is nothing to show.
var FORM_SKIP = { goal: 1, summary: 1, refs: 1 };
export function formShowVal(v) { return Array.isArray(v) ? v.join(', ') : typeof v === 'object' && v ? JSON.stringify(v) : String(v); }
export function formTone(k, v) {
  if (k === 'verdict') return v === 'pass' ? 'pass' : v === 'fail' ? 'fail' : '';
  if (k === 'recommendation') return v === 'stop' || v === 'rework' ? 'warn' : '';
  return '';
}
function storyFormParts(task, it) {
  var f = it.form; if (!f) return null;
  var vals = f.values || {}, locked = {};
  (f.fields || []).forEach(function(x) { if (x.locked !== undefined ? x.locked : x.fill === 'creator') locked[x.name] = 1; });
  var chips = [], folds = [];
  Object.keys(vals).forEach(function(k) {
    var v = vals[k];
    if (FORM_SKIP[k] || locked[k] || v === undefined || v === null || v === '' || (Array.isArray(v) && !v.length)) return;
    var s = formShowVal(v);
    if (s.length <= 40 && s.indexOf('\n') < 0) chips.push({ k: k, v: s, tone: formTone(k, s) });
    else {
      var line = s.split('\n').filter(function(l) { return l.trim(); })[0] || '';
      line = line.replace(/^\s*(?:#+\s*|>\s*|[-*+]\s+|\d+[.)]\s+)/, '')
        .replace(/\*\*([^*]+)\*\*/g, '$1')
        .replace(/\*([^*\s][^*]*)\*/g, '$1')
        .replace(/`([^`]+)`/g, '$1')
        .trim();
      folds.push({ k: k, html: renderRich(s), preview: line.length > 80 ? line.slice(0, 79) + '…' : line });
    }
  });
  if (!chips.length && !folds.length) return null;
  return { chips: chips, folds: folds, key: 'sb-form:' + task.id + ':' + it.key };
}

// opts: { total } the task's Changes total (/api/diff, null while it loads) for the Result card
export function renderStoryBlock(task, b, opts) {
  var it = b.it, st = storyState(it), role = it.role || 'agent', runs = b.runs, run = runs[runs.length - 1];
  var attempt = b.attempt || 1;
  var rep = lastOf(b.entries, 'REPORT'), blk = currentBlock(b.entries), reply = lastOf(b.entries.filter(function(e) { return !e.agent; }), 'HUMAN_REPLY');
  var appr = lastOf(b.entries, 'APPROVE');
  // An item that ran and wrote BLOCKED is auto-dropped when a director closes the task;
  // keep it as 'blocked' so the story shows what it hit instead of striking it through.
  if (st === 'dropped' && blk) st = 'blocked';
  var isResult = st === 'done' && !!((rep && rep.close) || it.final);
  var isLogic = role === 'planner' && st === 'done' && !isResult;
  var isReady = st === 'planned' && it.state === 'ready';
  var text = function(s) { return renderLead(cleanLead(String(s || '').trim())); };
  // planned work says what it waits for (or that it is ready); the rest says how it stands
  var shorten = function(t) { t = String(t || ''); return t.length > 32 ? t.slice(0, 31) + '…' : t; };
  var waitsOn = (it.after || []).filter(function(k) { var d = itemByKey(task, k); return !d || d.state !== 'done'; })
    .map(function(k) { var d = itemByKey(task, k); return shorten(d ? d.title || k : k); });
  var plannedTag = [attempt > 1 ? 'attempt ' + attempt : '', isReady ? 'ready' : waitsOn.length ? 'after ' + waitsOn.join(', ') : ''].filter(Boolean).join(' · ');
  var tag = { blocked: attempt > 1 ? 'blocked · attempt ' + attempt : 'blocked', dropped: 'dropped',
    running: attempt > 1 ? 'working · attempt ' + attempt : 'working', done: attempt > 1 ? 'attempt ' + attempt : '',
    planned: plannedTag }[st];   // an item that waits for a person says so with its ? marker alone
  var stateTip = { planned: isReady ? 'Ready' : 'Planned', running: 'Working', done: isResult ? 'Result' : 'Done',
    blocked: 'Blocked', dropped: 'Dropped',
    you: it.waits_for === 'answer' ? 'Needs your answer' : 'Needs your approval' }[st] || st;

  var question = role === 'human';
  var asker = question ? askerOf(task, it) : null;
  // The main timeline is a clean line of what happened: one line per item (the head of its latest outcome) and
  // the link into its thread. Everything else that belongs to the item (the full report or block, earlier
  // attempts, the brief, changes, the conversation) lives in that thread. A task's result is the
  // exception: it is the answer, shown whole. A done step keeps only its file icons, bare, on its first line.
  // a report no longer repeats the title: the CLI warns when it does, so the line shows the text as written
  var noTitle = function(s) { return cleanLead(String(s || '').trim()); };
  var head = function(s) { return text(splitSummary(noTitle(s)).head); };
  var body = '', files = [], answer = null;
  var card = question && cardOpen(it);   // an open question with a form: its card is drawn in place of the output
  if (st === 'running') {
    var note = lastOf(b.entries.filter(function(e) { return !FOLDED[e.action]; }));
    body = note ? escapeHtml(splitSummary(noTitle(note.summary)).head) : '';
  } else if (st === 'done' && rep) {
    if (isResult) body = text(rep.summary);   // its files are the Result's handoff, drawn last (resultParts)
    else if (!isLogic) files = entryFiles(rep);   // a step that wrote a file (a ref .md, say) shows its icon
    if (!isResult) body = isLogic ? escapeHtml(splitSummary(noTitle(rep.summary)).head) : head(rep.summary);
  } else if (st === 'blocked' && blk) {
    body = head(blk.reason || blk.summary);
  } else if (question && st === 'done') {
    // an answered question: the REPORT's summary (above), else, on an older board, the person's last answer
    var ans = lastOf(b.entries.filter(function(e) { return (e.action === 'HUMAN_REPLY' && !e.reject && !e.agent) || e.action === 'RESOLVE'; }));
    var ansText = ans ? String(ans.text || ans.summary || '').trim() : '';
    body = ansText ? head(ansText) : '';
  } else if (question && !card) {
    // an open question without a form: the text after its title (the title is already the headline)
    var gf = it.form && (it.form.fields || []).filter(function(f) { return f.name === 'goal'; })[0];
    var rest = String((gf && gf.value) || it.goal || '').split('\n').slice(1).join('\n').trim();
    body = rest ? head(rest) : '';
  } else if (st === 'you' && it.question) {
    body = '<span class="sb-asks"><b>Asks:</b> ' + head(it.question) + '</span>';
  } else if (st === 'you' && rep) {
    body = head(rep.summary);
  } else if (st === 'you') {
    body = escapeHtml(it.waits_for === 'answer' ? 'Waiting for a person to answer.' : 'Starts once a person approves it.');
  }


  var spec = null;   // the brief heads the item's thread, not the timeline

  var meta = [], metaTip = [];
  if (runs.length) {
    var secs = 0, timed = false;
    runs.forEach(function(r) {
      if (r.finished_at && r.started_at) { secs += r.finished_at - r.started_at; timed = true; }
    });
    meta.push(fmtClock(b.firstStart || runs[0].started_at || run.started_at));   // first run: where the block sits   // the row shows only the time; the rest is its hover
    if (timed) metaTip.push(Math.round(secs) + 's');
    // the item's cost comes from the stored fold (the total across its attempts), not summed from runs here
    if (typeof it.cost_usd === 'number' && it.cost_usd > 0) metaTip.push('$' + it.cost_usd.toFixed(3));
    if (runs.length > 1) metaTip.push(runs.length + ' attempts');
    if (run && runModelName(run)) metaTip.push(runModelName(run));
  } else if (b.ts && st !== 'planned' && st !== 'you') {
    meta.push(fmtClock(b.ts));   // no run of its own (a report written outside a run): when it said it
  }
  var bad = run && run.outcome && run.outcome !== 'ok' && st !== 'done';
  var tip = [stateTip, it.key, (it.after || []).length ? 'after ' + it.after.join(', ') : '',
    appr ? 'approved by ' + (appr.author || 'a person') : '',
    run && run.session_id ? 'session ' + run.session_id : ''].filter(Boolean).join(' · ');
  // the rail marker's glyph; its shape and colour come from the state (CSS)
  var mark = isResult || st === 'done' ? (isLogic ? '' : '✓') : { blocked: '!', you: '!', dropped: '–' }[st] || '';

  // The main timeline shows what happened, not what to do: no buttons here. An item that waits for a person
  // or is blocked has one way in, its thread link ("Reply" before anyone wrote, then "N replies"); the
  // thread's composer holds Reply, Resolve, Reject and Drop.
  var actionsModel = null;
  var needsYou = st === 'you' || st === 'blocked';
  var link = threadLink(task, it);
  if (!link && needsYou && itemActions(it).length) link = { key: it.key, label: '', people: [], lastTs: 0, note: '', last: null };
  if (link && needsYou && !card) link.reply = true;
  if (link && !link.label && !link.note && !link.reply) link = null;

  // a done worker's filled output fields: short values as chips, long text under one fold (N=0: nothing)
  var formParts = st === 'done' && !isResult && !isLogic ? storyFormParts(task, it) : null;
  var res = isResult ? resultParts(task, (opts || {}).total, entryFiles(rep), task.status) : null;
  return { kind: 'story', model: {
    st: st, ready: isReady, result: isResult, res: res, logic: isLogic, hue: ROLE_HUE[role] || 'var(--text-faint)',
    key: it.key, eid: 'item:' + it.key, tip: tip, anchors: (b.priorEntries || []).concat(b.entries).map(function(e) { return e.id || ''; }),
    running: st === 'running', mark: mark, stateTip: stateTip,
    title: isResult ? (role === 'planner' ? 'Result' : 'Result · ' + (it.title || it.key)) : (it.title || it.key),
    // a question is not an agent's work: its pill is the agent that asks, in front of the title
    role: question ? '' : role, model: run ? runModelName(run) : (it.model || ''),
    ask: question ? { name: asker.role || '', hue: asker.role && ROLE_HUE[asker.role] || 'var(--text-sub)',
      verb: st === 'done' ? 'asked' : 'asks you' } : null,
    tag: question ? '' : tag || '', bad: bad ? run.outcome : '',
    meta: meta.join(' · '), metaTip: metaTip.join(' · '), bodyHtml: body, answer: answer, spec: spec,
    actions: actionsModel,
    diff: !isResult && it.git && it.git.diff_ref && ((it.git.files || []).length || it.git.added || it.git.deleted) ? {
      item: it.key, files: plural((it.git.files || []).length, 'file'), added: it.git.added || 0, deleted: it.git.deleted || 0 } : null,
    files: files.map(fileModel), thread: link, form: formParts,
    card: card ? { task: task, item: it, thread: itemThread(task, it.key) } : null,
    // the hover actions: reply in the item's thread (where its composer takes one) and copy the session's
    // resume command; a block that already shows its own buttons (it needs you) gets none
    acts: isLogic || needsYou ? null : {
      reply: false,   // replying happens in the thread, through its link
      session: question ? asker.session : st !== 'running' ? runResumeCommand(run) : '',
    },
  } };
}

// ---- The Result card (docs/design/step-outputs-and-diff.md, Result card) -------------------------
// One commit-style card for every resolved task: the planner's --close REPORT (it.final) and a RESOLVE_TASK
// (a person's resolve, or an auto-resolved task) alike. Top to bottom: summary (the why), the Changes row,
// Deliverables, status chips, handoff last. Its numbers come from the Changes total (/api/diff, fetched for
// the task in view) or, while that loads, from the steps' git summaries: /api/state runs no git.

// The task's artifacts: the handoff docs and item diffs of every item (the open item's first).
export function taskArtifacts(task, openKey) {
  var out = [], seen = {};
  workItemsOf(task).slice().sort(function(a, b) { return (b.key === openKey) - (a.key === openKey); }).forEach(function(it) {
    threadArtifacts(it, itemThread(task, it.key)).forEach(function(a) { if (!seen[a.path]) { seen[a.path] = 1; out.push(a); } });
  });
  return out;
}

var GIT_STATE = { active: 'unmerged', merged: 'merged', removed: 'not merged', absent: '' };
export var RESULT_TOP_FILES = 8;

// The task's change at task scope: { files: [{ path, status, added, deleted }], added, deleted, branch, state,
// loading }. total: the Changes tab's task total (the same list), else the steps' summaries summed by path.
export function resultDiff(task, total) {
  if (total && !total.error && Array.isArray(total.files)) {
    var files = total.files.map(function(f) {
      return { path: f.path, status: f.binary ? 'binary' : f.status || 'modified', added: f.added || 0, deleted: f.deleted || 0 };
    });
    return { files: files, added: total.added || 0, deleted: total.deleted || 0, branch: total.branch || '',
      state: total.source === 'commit' ? 'merged' : GIT_STATE[total.state] || '', loading: false };
  }
  // Step diffs are cumulative on a worktree: take the latest non-director step with files, never a sum.
  var by = {}, order = [], pick = null, DIR = { planner: 1, chair: 1 };
  (task.items || []).forEach(function(it) {
    if (DIR[it.role] || !(it.git && it.git.diff_ref && (it.git.files || []).length)) return;
    if (task.worktree || task.merge) pick = it;
    else {
      it.git.files.forEach(function(f) {
        var p = typeof f === 'string' ? f : f && f.path;
        if (!p) return;
        if (!by[p]) { by[p] = { path: p, status: 'modified', added: 0, deleted: 0 }; order.push(p); }
        by[p].status = f.status || by[p].status; by[p].added += f.added || 0; by[p].deleted += f.deleted || 0;
      });
    }
  });
  if (pick) pick.git.files.forEach(function(f) {
    var p = typeof f === 'string' ? f : f && f.path;
    if (!p) return;
    if (!by[p]) order.push(p);
    by[p] = { path: p, status: f.status || 'modified', added: f.added || 0, deleted: f.deleted || 0 };
  });
  var fs = order.map(function(p) { return by[p]; });
  return { files: fs, added: fs.reduce(function(n, f) { return n + f.added; }, 0), deleted: fs.reduce(function(n, f) { return n + f.deleted; }, 0),
    branch: task.merge && task.merge.branch || (task.worktree ? 'blast/' + task.id : ''),
    state: task.merge ? 'merged' : '', loading: !total };
}

// A done item's form value, '' when unset
function formValue(it, name) {
  var v = it.form && it.form.values ? it.form.values[name] : undefined;
  return v === undefined || v === null ? '' : String(v).trim();
}

// The decisions and findings a task without a diff delivers: the last few done items' decision,
// recommendation and findings fields (a chair's decision, an explorer's findings).
function resultFields(task) {
  var out = [];
  workItemsOf(task).filter(function(it) { return it.state === 'done' && it.role !== 'planner' && it.role !== 'human'; }).reverse()
    .forEach(function(it) {
      if (out.length >= 4) return;
      var src = it.title || it.key, rec = formValue(it, 'recommendation');
      ['decision', 'findings'].forEach(function(name) {
        var v = formValue(it, name);
        if (!v || out.length >= 4) return;
        out.push({ kind: 'field', item: it.key, label: name === 'decision' ? 'Decision' : 'Findings' + (rec ? ' · ' + rec : ''),
          src: src, html: renderInline(splitSummary(cleanLead(v)).head) });
      });
    });
  return out.reverse();
}

// The latest reviewer's verdict: { label: 'review: pass', cls } or null
function reviewChip(task) {
  var rv = workItemsOf(task).filter(function(it) { return it.role === 'reviewer' && it.state === 'done' && formValue(it, 'verdict'); }).pop();
  if (!rv) return null;
  var v = formValue(rv, 'verdict');
  return { kind: 'review', label: 'review: ' + v, cls: v === 'pass' ? 'is-pass' : v === 'fail' ? 'is-fail' : '', tip: rv.title || rv.key };
}

// The parts under the Result's summary. own: the closing record's files (its handoff); status: how it closed.
// { changes: { added, deleted, files, branch, state } | null, deliverables: [...], more, chips: [...], handoff: [...] }
export function resultParts(task, total, own, status) {
  var d = resultDiff(task, total), n = d.files.length;
  var arts = taskArtifacts(task).filter(function(a) { return !a.diff; });
  var ownPaths = {};
  (own || []).forEach(function(f) { ownPaths[f.path] = 1; });
  var changed = {};
  d.files.forEach(function(f) { changed[f.path] = 1; });
  var isHandoff = function(p) { return /^refs\//.test(p); };
  var deliverables = [], handoff = [];
  if (n) {
    // the changed files (each an anchor into the task diff), then the docs the steps wrote that the diff lacks
    d.files.slice(0, RESULT_TOP_FILES).forEach(function(f) {
      deliverables.push({ kind: 'diff', path: f.path, status: f.status, added: f.added, deleted: f.deleted });
    });
    arts.forEach(function(a) {
      if (!changed[a.path] && !ownPaths[a.path] && !isHandoff(a.path)) deliverables.push({ kind: 'file', file: fileModel({ path: a.path }), from: a.from });
    });
    handoff = (own || []).map(fileModel);
  } else {
    // no diff (docs, research, decisions): what the task delivered is its documents and decisions
    var seen = {};
    (own || []).concat(arts).forEach(function(a) {
      if (seen[a.path]) return;
      seen[a.path] = 1;
      deliverables.push({ kind: 'file', file: fileModel({ path: a.path }), from: a.from || '' });
    });
    deliverables = resultFields(task).concat(deliverables);
  }
  var chips = [];
  var commit = (task.merge && task.merge.commit) || (d.state === 'merged' && total && total.commit) || '';
  if (commit) chips.push({ kind: 'merge', label: 'merged', sha: String(commit).slice(0, 7), tip: String(commit) });
  var rv = reviewChip(task);
  if (rv) chips.push(rv);
  if (status && status !== 'RESOLVED' && status !== 'EXPLORING') chips.push({ kind: 'status', label: statusLabel(status).toLowerCase(), cls: 'is-warn' });
  return {
    changes: n ? { added: d.added, deleted: d.deleted, files: plural(n, 'file'), branch: d.branch, state: d.state, loading: d.loading } : null,
    deliverables: deliverables, more: Math.max(0, n - RESULT_TOP_FILES), chips: chips, handoff: handoff,
  };
}

// A task closed by RESOLVE_TASK with no planner --close REPORT of its own (a person resolved it, or an
// auto-resolved task): the same Result card, its summary the resolve text.
// The harness's auto-close lines (blast/harness/handlers.py): no takeaway of their own
var GENERIC_CLOSE = /^(every route reached done\.?|every item is done or dropped\.?)$/i;
export function isGenericClose(summary) {
  var first = String(summary || '').trim().split('\n')[0].trim();
  return !first || GENERIC_CLOSE.test(first);
}

// The latest REPORT summary of a done step that is not routing logic (nor the planner or a person), '' when none
export function lastStepSummary(task) {
  var best = '';
  entriesOf(task).forEach(function(e) {
    if (e.action !== 'REPORT' || !e.item) return;
    var it = itemByKey(task, e.item);
    if (!it || it.state !== 'done' || it.role === 'logic' || it.role === 'planner' || it.role === 'human') return;
    var s = String(e.summary || '').trim();
    if (s) best = s;
  });
  return best;
}

export function renderResolveResult(task, entry, opts) {
  var status = entry.status || 'RESOLVED';
  var own = entryFiles(entry);
  var said = String(entry.summary || '').trim();
  // an auto-closed task: its takeaway is the last step's report, not the harness's boilerplate
  if (isGenericClose(said)) said = lastStepSummary(task) || said;
  var text = cleanLead(said);
  return { kind: 'story', model: {
    st: 'done', ready: false, result: true, logic: false, hue: 'var(--accent-green)',
    key: '', eid: entry.id || '', tip: 'Result · ' + statusLabel(status) + (entry.author ? ' · ' + entry.author : ''),
    anchors: [entry.id || ''], running: false, mark: '✓', stateTip: 'Result', title: 'Result', role: '', model: '',
    ask: null, tag: '', bad: '', meta: entry.timestamp ? fmtClock(entry.timestamp) : '', metaTip: entry.author || '',
    bodyHtml: text ? renderLead(text) : '', answer: null, spec: null, actions: null, diff: null, files: [], thread: null,
    card: null, acts: null, res: resultParts(task, (opts || {}).total, own, status),
  } };
}

// The RESOLVE_TASK that closes a task with no planner Result of its own: the last one, unless it closes a
// planner --close REPORT (its refs name the report) or the task was reopened since. null otherwise.
export function closingResolve(task) {
  if (task.status === 'EXPLORING') return null;
  var ents = entriesOf(task), res = lastOf(ents, 'RESOLVE_TASK');
  if (!res) return null;
  var reports = {};
  ents.forEach(function(e) { if (e.action === 'REPORT' && e.close) reports[e.id] = 1; });
  if ((res.refs || []).some(function(r) { return reports[r]; })) return null;
  return res;
}

// The agent behind a question item: the director item whose report proposed it (``by``), its role,
// and the command to resume that agent's last session ('' when it left none).
export function askerOf(task, it) {
  var by = it.by || it.parent || '';
  var owner = by ? itemByKey(task, by) : null;
  var role = owner ? owner.role : by ? by.split('@')[0] : '';
  var runs = by ? (task.runs || []).filter(function(r) { return r.item === by; }) : [];
  return { key: by, role: role, session: runs.length ? runResumeCommand(runs[runs.length - 1]) : '' };
}

export function commentCount(n) { return n + (n === 1 ? ' comment' : ' comments'); }

export function replies(n) { return n + (n === 1 ? ' reply' : ' replies'); }

// The line under an item once its thread has a conversation (Slack's rule: no replies, no link):
// "3 replies · you, implementer · last reply 12 min ago", and a reply not yet taken says so.
// Counts are cached on the task object (a refresh brings new objects). null: no conversation yet.
// { key, label, people: [{ name, hue, person }], lastTs, note }
export function threadLink(task, it) {
  if (!task._threadCounts) task._threadCounts = threadCounts(task);
  var c = task._threadCounts[it.key];
  if (!c) return null;
  var note = c.thread ? ''   // a root's replies wait for the agent's comment turn, not for a run of the item
    : c.queued ? replies(c.queued) + ' queued · runs after this turn'
    : c.pending && it.role !== 'human' && (it.state === 'ready' || it.state === 'waiting') ? 'reply waiting for its turn' : '';
  if (!c.count && !note) return null;
  var people = c.people.map(function(a) { return { name: /^human$/i.test(a) ? 'you' : a, hue: 'var(--person)', person: true }; });
  if (c.answers) people.push({ name: it.role || 'agent', hue: ROLE_HUE[it.role] || 'var(--text-sub)', person: false });
  // a question's conversation is comments (the person's and the agent's); the line shows the last one's first line
  var q = it.role === 'human';
  return { key: it.key, label: c.count ? (q ? commentCount(c.count) : replies(c.count)) : '', people: people, lastTs: c.lastTs, note: note,
    last: (q || c.thread) && c.count && c.last && c.last.text ? { who: c.last.person ? (/^human$/i.test(c.last.author) ? 'you' : c.last.author) : c.last.author, text: c.last.text } : null };
}

export function itemActionsModel(task, it) {
  var acts = itemActions(it);
  if (!acts.length) return null;
  var label = { reply: 'Reply', resolve: resolveKind(it).label, reject: 'Reject', approve: 'Approve', retry: 'Retry', drop: 'Drop' };
  return {
    taskId: task.id || '', key: it.key, id: (task.id || '') + ':' + it.key, input: false, human: it.role === 'human', waitsFor: it.waits_for || null,
    hint: it.waits_for ? 'Reply to the agent…' : 'Reply to clear the block (needed to drop: the reason)…',
    buttons: acts.map(function(a) { return { act: a, label: label[a], title: a === 'resolve' ? resolveKind(it).title : '' }; }),
  };
}

// DROP / HOLD / RELEASE: harness bookkeeping, one faint line
export function renderQuietRow(task, e) {
  var what;
  if (e.action === 'DROP') {
    what = 'dropped ' + (e.keys || []).map(function(k) { var i = itemByKey(task, k); return '<b>' + escapeHtml(i ? i.title || k : k) + '</b>'; }).join(', ');
  } else {
    what = e.action === 'HOLD' ? 'held the task' : 'released the task';
  }
  var reason = String(e.reason || '').trim();
  return eventRow({
    cls: 'is-quiet', eid: e.id, title: (e.id || '') + (e.timestamp ? ' · ' + fmtFull(e.timestamp) : ''),
    icon: ICON_PLUS, label: escapeHtml(e.author || 'blast') + ' ' + what + (reason ? ' ·' : ''),
    headHtml: escapeHtml(splitSummary(reason).head), expandable: false,
  });
}

export function renderAgentCard(task, it) {
  var run = it.run, rows = it.rows;
  var role = run.role || run.author || 'agent';
  var lastOf = function(f) { var m = rows.filter(function(x) { return f(x.e); }); return m.length ? m[m.length - 1].e : null; };
  var rep = lastOf(function(e) { return e.action === 'REPORT'; });
  var text = function(e) { return renderLead(cleanLead(((e && e.summary) || '').trim())); };

  var out = '', files = [];
  if (rep) {
    out = text(rep);
    files = entryFiles(rep);
  } else if (rows.length) {
    out = text(rows[rows.length - 1].e);
  }

  var secs = run.finished_at && run.started_at ? Math.round(run.finished_at - run.started_at) : null;
  var meta = [fmtClock(run.started_at)];
  if (secs !== null) meta.push(secs + 's');
  if (typeof run.cost_usd === 'number') meta.push('$' + run.cost_usd.toFixed(3));
  var bad = run.outcome && run.outcome !== 'ok';
  var m = runModelName(run);

  return { kind: 'card', model: {
    working: !!run.active, hue: ROLE_HUE[role] || 'var(--border-subtle)', eid: run.started || '',
    tip: [run.author, run.session_id ? 'session ' + run.session_id : '', run.started].filter(Boolean).join(' · '),
    anchors: rows.map(function(x) { return x.e.id || ''; }), role: role, model: m, bad: bad ? run.outcome : '',
    meta: meta.join(' · '), outHtml: out, files: files.map(fileModel),
  } };
}

// The header line of an item task: items by state, spend, held; and who is running.
export function planBadge(task) {
  var parts = [];
  var its = workItemsOf(task);
  var act = activePlanRuns(task);
  if (its.length) {
    var done = countItems(its, 'done'), run = countItems(its, 'running');
    var plan = its.length - done - run - countItems(its, 'blocked') - countItems(its, 'dropped');
    var summary = done + '/' + its.length + ' done';
    if (run && !act.length) summary += ', ' + run + ' running';
    else if (plan === its.length) summary += ' (all planned)';
    else if (!run && plan > 0) summary += ', ' + plan + ' planned';
    if ((task.waiting_on_person || []).length) summary += ', ' + task.waiting_on_person.length + ' waiting for you';
    parts.push(summary);
  }
  if (task.held) parts.push('held');
  else if (task.status === 'EXPLORING' && task.run === 'idle') parts.push('not started');
  parts.push('$' + planCost(task).toFixed(2) + (task.max_cost_usd ? ' of $' + Number(task.max_cost_usd).toFixed(2) : ''));
  if (act.length) {
    parts.push(act.map(function(x) { return runWho(x.run); }).join(', ') + ' running');
  }
  return parts.join(' · ');
}

export function avatarModel(author) {
  var words = String(author).split(/[-_\s.]+/).filter(function(w) { return w && !/^agent$/i.test(w); });
  var initials = (words.length > 1 ? words[0][0] + words[1][0] : (words[0] || String(author)).slice(0, 2)).toUpperCase();
  var hue = 'var(--text-sub)';
  if (!/^human$/i.test(author)) {
    var h = 0;
    for (var i = 0; i < author.length; i++) h = (h * 31 + author.charCodeAt(i)) >>> 0;
    hue = 'var(' + AVATAR_HUES[h % AVATAR_HUES.length] + ')';
  }
  return { initials: initials, hue: hue };
}

export function renderDaySep(ts) {
  var d = new Date(ts * 1000), today = new Date(), yday = new Date();
  yday.setDate(today.getDate() - 1);
  var label = d.toDateString() === today.toDateString() ? 'Today'
    : d.toDateString() === yday.toDateString() ? 'Yesterday'
    : d.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric',
        year: d.getFullYear() === today.getFullYear() ? undefined : 'numeric' });
  return { kind: 'sep', model: { label: label } };
}

// Who wrote a record. Almost everything is an agent's, so an agent is named by its role pill (role
// colour; an author with no known role gets a stable colour of its own) and gets no face. A person is
// the exception and gets one: initials and a card. "human" reads as "You". ``via``: who typed it for them.
export function speakerModel(entry) {
  var author = String((entry && entry.author) || 'agent');
  var via = (entry && typeof entry.via === 'string' && entry.via) || '';
  var person = /^human$/i.test(author) || !!via || (entry && entry.action === 'HUMAN_REPLY');
  if (person) {
    var you = /^human$/i.test(author);
    return { person: true, name: you ? 'You' : author, initials: you ? '' : avatarModel(author).initials,
      via: via, title: author + (via ? ' via ' + via : '') };
  }
  var role = Object.keys(ROLE_HUE).filter(function(r) { return r !== 'human' && author.toLowerCase().indexOf(r) !== -1; })[0];
  return { person: false, name: role || author, hue: role ? ROLE_HUE[role] : avatarModel(author).hue, via: '', title: author };
}

export function renderMessage(entry, cont, turnNum, opts) {
  opts = opts || {};
  var author = entry.author || 'agent';
  var eid = entry.id || '';
  var kind = entryKind(entry);

  var facts = [];
  var actionData = ['PROPOSE', 'SPIKE_RESULT', 'CRITIQUE'].includes(entry.action) ? null : entry.data;
  if (actionData) Object.keys(actionData).forEach(function(k) {
    var v = actionData[k];
    if (k !== 'file' && v !== null && typeof v !== 'object') facts.push({ k: k, v: String(v) });
  });
  (entry.links || []).forEach(function(link) { facts.push({ k: link.relation, v: link.id }); });
  if (entry.confidence !== undefined) facts.push({ k: 'confidence', v: String(entry.confidence) });
  var files = entryFiles(entry).map(fileModel);
  // More than a line of facts and files folds behind a count until the message is opened
  var foldMeta = facts.length + files.length > 3;
  var counts = [];
  if (foldMeta && facts.length) counts.push(facts.length + (facts.length === 1 ? ' fact' : ' facts'));
  if (foldMeta && files.length) counts.push(files.length + (files.length === 1 ? ' file' : ' files'));

  var text = cleanLead((entry.summary || '').trim());
  return { kind: 'msg', model: {
    eid: eid, cont: !!cont, foldMeta: foldMeta, author: author, speaker: speakerModel(entry), kind: kind,
    // a person's words have no model
    model: speakerModel(entry).person ? '' : opts.model || '', time: fmtClock(entry.timestamp), timeTitle: fmtFull(entry.timestamp),
    leadHtml: text ? renderLead(text) : '', facts: facts, files: files, counts: counts.join(' \u00b7 '),
  } };
}

export function eventRow(o) {
  var s = splitSummary(o.text || '');
  var expandable = o.expandable !== undefined ? o.expandable : s.hasMore;
  return { kind: 'evt', model: {
    eid: o.eid || '', cls: o.cls || '', title: o.title || '', icon: o.icon, expandable: !!expandable, open: !!o.open,
    labelHtml: o.label, headHtml: o.headHtml !== undefined ? o.headHtml : renderInline(s.head),
    bodyHtml: expandable ? renderRich(s.full) : '',
  } };
}

// CONTINUE is routine: one quiet line. STOP is the turn's outcome: it reads
// brighter and starts open; amber when a rule forced it.
export function renderDeciderRow(entry, closedNext) {
  var isStop = entry.verdict === 'STOP';
  var text = (entry.summary || '').trim() || 'Decider judgment recorded.';
  // The engine prefixes mechanical stops with "[Mechanical Stop: RULE] "; the rule goes in the label
  var m = /^(?:\[Mechanical Stop: ([A-Z_]+)\]\s*)+/.exec(text);  // some records repeat it
  var rule = m ? m[1] : null;
  if (m) text = text.slice(m[0].length);
  // ...and the label already says "Turn N · Decider: stop"
  text = text.replace(/^Turn\s+\d+\s+Decider:\s*(STOP|CONTINUE)\.?\s*/i, '') || 'Decider judgment recorded.';
  var forced = !!FORCED_STOPS[rule];
  var ruleLabel = rule ? (FORCED_STOPS[rule] || rule.toLowerCase().replace(/_/g, ' ')) : '';
  var left = entry.budget_remaining !== undefined
    ? entry.budget_remaining + (entry.budget_remaining === 1 ? ' turn left' : ' turns left') : '';
  var label = 'Decider: ' + escapeHtml(isStop ? 'stop' : String(entry.verdict || 'continue').toLowerCase()) +
    (ruleLabel ? ' · <span class="rule-tag">' + escapeHtml(ruleLabel) + '</span>' : '') +
    (left ? ' · ' + left : '');
  // The one-line view leads with the reason, not the rule check the label already sums up
  var head = text.replace(/^Mechanical rules pass(?:ed)?\s*(?:\([^)]*\))?\s*[.;:,]?\s*/i, '');
  if (ruleLabel) head = head.replace(/^Mechanical hard[- ]stop[^:]*:\s*[^.]*\.\s*/i, '');
  return eventRow({
    headHtml: renderInline(splitSummary(head || text).head),
    cls: 'is-decider' + (isStop ? ' is-stop' : '') + (forced ? ' is-forced' : ''),
    eid: entry.id, title: (entry.id || '') + (entry.timestamp ? ' · ' + fmtFull(entry.timestamp) : ''),
    icon: isStop ? (forced ? ICON_HALT : ICON_CHECK) : ICON_NEXT,
    label: label, text: text, expandable: true, open: isStop && !closedNext,
  });
}

// "started the task · set cost cap $7.5": what a TASK_SETTINGS event changed. A run that goes to running
// is a start, or a resume when its note says so.
function settingsText(entry, note) {
  var c = entry.changes || {}, parts = [];
  if (c.run === 'running') parts.push(/^Resumed/i.test(note) ? 'resumed the task' : 'started the task');
  else if (c.run === 'paused') parts.push('paused the task');
  else if (c.run === 'idle') parts.push('stopped the task');
  if ('max_cost_usd' in c) parts.push('set cost cap $' + Number(c.max_cost_usd));
  if ('max_attempts' in c) parts.push(c.max_attempts ? 'set attempts per item ' + c.max_attempts : 'reset attempts per item');
  if ('models' in c) {
    var ms = Object.keys(c.models || {}).sort().map(function(r) { return r + '=' + c.models[r]; });
    parts.push(ms.length ? 'set models ' + ms.join(', ') : 'reset models');
  }
  return parts.join(' · ') || 'changed the settings';
}

// Task updates (budget, tags, reopening): one line each
export function renderEventRow(entry) {
  var who = '<b>' + escapeHtml(entry.author || 'blast') + '</b>';
  var label = '', icon = ICON_PLUS, text = (entry.reason || '').trim();
  if (entry.action === 'TASK_UPDATED') {
    var reopened = (entry.changes || {}).status === 'EXPLORING';
    var what = changeText(entry);
    if ((entry.changes || {}).merge && /^merged as [0-9a-f]+$/i.test(text)) {  // the label already names the commit
      what = what.replace(/(^| · )merge /, '$1merged ').replace(/^merged /, 'merged ');
      text = '';
      label = who + ' ' + escapeHtml(what);
    }
    if (!label) label = who + (reopened ? ' reopened the task' + (what ? ' · ' + escapeHtml(what) : '') : ' set ' + escapeHtml(what));
    if (reopened) icon = ICON_REOPEN;
    if (/^Budget extended by \d+ turn/i.test(text)) text = '';  // the default text repeats the label
  } else if (entry.action === 'TASK_SETTINGS') {
    label = who + ' ' + escapeHtml(settingsText(entry, text));
    if (/^(Started: the planner runs it|Paused|Resumed)$/.test(text)) text = '';  // the label already says it
  } else {
    label = who + ' ' + escapeHtml(String(entry.action || '').toLowerCase().replace(/_/g, ' '));
  }
  return eventRow({
    eid: entry.id, title: (entry.id || '') + (entry.timestamp ? ' · ' + fmtFull(entry.timestamp) : ''),
    icon: icon, label: label + (text ? ' ·' : ''), text: text,
  });
}

// Consecutive board events read as one faint line: "planner set tags auto · set budget 5", the author
// named once while it repeats. One event is drawn as before; a group keeps every id in its tooltip.
export function renderEventGroup(entries) {
  if (entries.length === 1) return renderEventRow(entries[0]);
  var parts = [], prev = null;
  entries.forEach(function(e) {
    var row = renderEventRow(e).model;
    var who = '<b>' + escapeHtml(e.author || 'blast') + '</b> ';
    var label = row.labelHtml.replace(/ ·$/, '');
    if (prev === (e.author || 'blast') && label.indexOf(who) === 0) label = label.slice(who.length);
    parts.push(label);
    prev = e.author || 'blast';
  });
  var last = entries[entries.length - 1];
  return eventRow({
    eid: last.id, title: entries.map(function(e) { return (e.id || '') + (e.timestamp ? ' · ' + fmtFull(e.timestamp) : ''); }).join('\n'),
    icon: ICON_PLUS, label: parts.join(' · '), text: '', expandable: false,
  });
}

// While a task is open, the stream ends in a "typing" line: whose move it is.
// When an agent run is in progress on it (task.active_run, from AGENT_STARTED
// without AGENT_FINISHED), the line names it and its dots pulse.
export function renderLiveTail(task) {
  var run = task.active_run;
  if (run) {
    var who = run.role || run.author || 'agent';
    return eventRow({
      cls: 'is-live is-working', icon: 'dots',
      title: [run.author, run.session_id ? 'session ' + run.session_id : '', run.started].filter(Boolean).join(' · '),
      label: '<b>' + escapeHtml(who) + '</b> working',
      headHtml: run.started_at ? '<span data-since="' + run.started_at + '" data-prefix="started ">started ' + relTime(run.started_at) + '</span>' : '',
      expandable: false,
    });
  }
  if (task.status !== 'EXPLORING') return '';
  var last = null, lastTs = 0;
  timelineOf(task).forEach(function(e) {
    last = e;
    if (e.timestamp > lastTs) lastTs = e.timestamp;
  });
  var label = (!last || (last.action === 'TASK_CREATED' && task.total_entries === 0)) ? 'Waiting for activity' : 'In progress';
  return eventRow({
    cls: 'is-live', icon: 'dots',
    label: label,
    headHtml: lastTs ? '<span data-since="' + lastTs + '" data-prefix="last entry ">last entry ' + relTime(lastTs) + '</span>' : '',
    expandable: false,
  });
}

