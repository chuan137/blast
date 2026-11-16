// Thread model builders: turn board data into the plain models the stream components draw.
// Pure apart from `fileModel`, which the page owns (it knows the open project) and injects.

import * as B from './board.js';
import * as T from './text.js';
import * as F from './format.js';
import { threadCounts, composerModel, runResumeCommand, resolveKind } from './thread.js';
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

export function renderPriorBlock(task, b) {
  var it = b.it, role = it.role || 'agent', run = b.run, attempt = b.attempt || 1;
  var rep = lastOf(b.entries, 'REPORT'), blk = lastOf(b.entries, 'BLOCKED'), retry = lastOf(b.entries, 'RETRY');
  // an attempt that stopped to ask a person: what it asked (the answer lives in the item's thread)
  var ask = !blk && !rep ? lastOf(b.entries, 'ASK') : null;
  var state = blk ? 'blocked' : rep ? 'done' : ask ? 'asked you' : (run && run.outcome && run.outcome !== 'ok' ? run.outcome : 'ran');
  var mark = blk ? '✕' : rep ? '●' : ask ? '?' : '◦';
  var raw = (blk && (blk.reason || blk.summary)) || (rep && rep.summary) || (ask && (ask.question || ask.summary)) || '';
  var head = splitSummary(cleanLead(String(raw).trim())).head;
  var text = function(s) { return renderLead(cleanLead(String(s || '').trim())); };
  var files = blk ? entryFiles(blk) : rep ? entryFiles(rep) : [];
  var meta = [];
  if (run) {
    meta.push(fmtClock(run.started_at));
    if (run.finished_at && run.started_at) meta.push(Math.round(run.finished_at - run.started_at) + 's');
    if (typeof run.cost_usd === 'number') meta.push('$' + run.cost_usd.toFixed(3));
  }
  return { kind: 'prior', model: {
    key: 'prior:' + (task.id || '') + ':' + it.key + ':' + attempt, eid: 'prior:' + it.key + ':' + attempt, attempt: attempt,
    hue: ROLE_HUE[role] || 'var(--text-faint)', anchors: b.entries.map(function(e) { return e.id || ''; }),
    mark: mark, title: it.title || it.key, role: role, model: run ? runModelName(run) : (it.model || ''),
    tag: 'attempt ' + attempt + ' · ' + state, head: head, meta: meta.join(' · '),
    bodyHtml: raw ? text(raw) : '', files: files.map(fileModel),
    retryHtml: retry && retry.prompt ? text(retry.prompt) : '',
  } };
}

export function renderStoryBlock(task, b) {
  var it = b.it, st = storyState(it), role = it.role || 'agent', runs = b.runs, run = runs[runs.length - 1];
  var attempt = b.attempt || 1;
  var rep = lastOf(b.entries, 'REPORT'), blk = currentBlock(b.entries), reply = lastOf(b.entries, 'HUMAN_REPLY');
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
  var body = '', files = [], answer = null;
  if (st === 'running') {
    var note = lastOf(b.entries.filter(function(e) { return !FOLDED[e.action]; }));
    body = note ? escapeHtml(splitSummary(cleanLead((note.summary || '').trim())).head) : '';
  } else if (st === 'done' && rep) {
    body = isLogic ? escapeHtml(splitSummary(cleanLead((rep.summary || '').trim())).head) : text(rep.summary);
    files = entryFiles(rep);
  } else if (st === 'done' && reply) {
    // a person's answer to a question: said by them, not the item's own output
    if (question) answer = { speaker: speakerModel(reply), bodyHtml: text(reply.text || reply.summary) };
    else body = text(reply.text || reply.summary);
  } else if (st === 'blocked' && blk) {
    body = text(blk.reason || blk.summary);
  } else if (st === 'you' && (rep || it.question)) {
    // what it waits with: its result (a report that awaits approval), then what it asks
    body = (rep ? text(rep.summary) : '') + (it.question ? '<div class="sb-asks"><b>Asks:</b> ' + text(it.question) + '</div>' : '');
    if (rep) files = entryFiles(rep);
  } else if (st === 'you') {
    body = escapeHtml(it.waits_for === 'answer' ? 'Waiting for a person to answer.' : 'Starts once a person approves it.');
  }

  // the message already opens with the item's title (a report whose first words are its heading): show it once
  var plainOf = function(h) { return String(h || '').replace(/<[^>]*>/g, '').replace(/&amp;/g, '&').replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#0?39;/g, "'").replace(/\s+/g, ' ').trim().toLowerCase(); };
  var ownTitle = plainOf(escapeHtml(it.title || ''));
  var hideTitle = !isResult && !!ownTitle && plainOf(body).indexOf(ownTitle) === 0;

  var spec = null;
  if (!isLogic && it.payload) {
    var pTarget = typeof it.payload === 'string' ? it.payload : (it.payload.target || it.payload.prompt || '');
    var pSuccess = typeof it.payload === 'object' ? (it.payload.success || '') : '';
    if (pTarget || pSuccess) {
      spec = { key: 'spec:' + (task.id || '') + ':' + it.key, preview: splitSummary(String(pTarget || pSuccess).trim()).head,
        targetHtml: pTarget ? text(pTarget) : '', successHtml: pSuccess ? text(pSuccess) : '' };
    }
  }

  var meta = [];
  if (runs.length) {
    var secs = 0, cost = 0, timed = false, priced = false;
    runs.forEach(function(r) {
      if (r.finished_at && r.started_at) { secs += r.finished_at - r.started_at; timed = true; }
      if (typeof r.cost_usd === 'number') { cost += r.cost_usd; priced = true; }
    });
    meta.push(fmtClock(run.started_at));
    if (timed) meta.push(Math.round(secs) + 's');
    if (priced) meta.push('$' + cost.toFixed(3));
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
  if (link && needsYou) link.reply = true;

  return { kind: 'story', model: {
    st: st, ready: isReady, result: isResult, logic: isLogic, hue: ROLE_HUE[role] || 'var(--text-faint)',
    key: it.key, eid: 'item:' + it.key, tip: tip, anchors: (b.priorEntries || []).concat(b.entries).map(function(e) { return e.id || ''; }),
    running: st === 'running', mark: mark, stateTip: stateTip, hideTitle: hideTitle,
    title: isResult ? (role === 'planner' ? 'Result' : 'Result · ' + (it.title || it.key)) : (it.title || it.key),
    // a question is not an agent's work: its pill is the agent that asks, in front of the title
    role: question ? '' : role, model: run ? runModelName(run) : (it.model || ''),
    ask: question ? { name: asker.role || '', hue: asker.role && ROLE_HUE[asker.role] || 'var(--text-sub)',
      verb: st === 'done' ? 'asked' : 'asks you' } : null,
    tag: question ? '' : tag || '', bad: bad ? run.outcome : '',
    meta: meta.join(' · '), bodyHtml: body, answer: answer, spec: spec,
    changes: st === 'done' ? changesModel(task, it) : null, actions: actionsModel,
    files: files.map(fileModel), thread: link,
    // the hover actions: reply in the item's thread (where its composer takes one) and copy the session's
    // resume command; a block that already shows its own buttons (it needs you) gets none
    acts: isLogic || needsYou ? null : {
      reply: false,   // replying happens in the thread, through its link
      session: question ? asker.session : st !== 'running' ? runResumeCommand(run) : '',
    },
  } };
}

// The agent behind a question item: the director item whose report proposed it (``by``), its role,
// and the command to resume that agent's last session ('' when it left none).
export function askerOf(task, it) {
  var by = it.by || '';
  var owner = by ? itemByKey(task, by) : null;
  var role = owner ? owner.role : by ? by.split('@')[0] : '';
  var runs = by ? (task.runs || []).filter(function(r) { return r.item === by; }) : [];
  return { key: by, role: role, session: runs.length ? runResumeCommand(runs[runs.length - 1]) : '' };
}

// Who a question reads as written by: the asking agent (its role), else, for a question no item asked, the
// person who added it (``added_by``), else the author of the message it hangs under.
export function questionAuthor(it, ask, parent) {
  if (ask.role) return ask.role === 'planner' ? 'claude-planner' : ask.role;
  return it.added_by || (parent && parent.author) || 'agent';
}

// A question item as the agent's message to the person: the asker's pill in front (the director item that
// raised it, else the author of the message it hangs under), "@you" and the question, and under it the line
// into its thread ("1 reply · you · last reply …", or "Reply" before anyone wrote). The conversation lives in
// that thread; a resolved question also shows the answer, the last reply, nested under it.
// { key, eid, st, open, mark, speaker, time, timeTitle, title, thread, answer }
export function questionModel(task, b, parent) {
  var it = b.it, st = storyState(it), open = st === 'you' || st === 'planned';
  var ask = askerOf(task, it);
  var author = questionAuthor(it, ask, parent);
  var last = st === 'done' ? lastOf((b.entries || []).filter(function(e) { return e.action === 'HUMAN_REPLY' && !e.reject; })) : null;
  var link = threadLink(task, it);
  return { kind: 'question', model: {
    key: it.key, eid: 'item:' + it.key, st: open ? 'open' : st, open: open,
    mark: open ? '!' : { done: '✓', blocked: '!', dropped: '–' }[st] || '?',
    state: open ? '' : { done: 'resolved', blocked: 'rejected', dropped: 'dropped' }[st] || st,
    speaker: speakerModel({ author: author }), time: fmtClock(it.added_at), timeTitle: fmtFull(it.added_at),
    title: it.title || it.key, thread: link,
    answer: last ? { speaker: speakerModel(last), html: renderLead(cleanLead(String(last.text || last.summary || '').trim())) } : null,
    anchors: (b.entries || []).map(function(e) { return e.id || ''; }),
  } };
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

// What the Changes component draws for an item's git state
export function changesModel(task, it) {
  var g = it.git;
  if (!g || !(g.files || []).length && !(g.commits || []).length) return null;
  return {
    key: 'changes:' + (task.id || '') + ':' + it.key, diffRef: g.diff_ref || '',
    fileCount: plural((g.files || []).length, 'file'), added: g.added || 0, deleted: g.deleted || 0,
    commitCount: plural((g.commits || []).length, 'commit'),
    files: (g.files || []).map(function(f) { return { path: f.path, added: f.added || 0, deleted: f.deleted || 0 }; }),
  };
}

export function renderWorktreeBadge(g) {
  if (!g || !g.path) return '';
  if (!g.exists) return 'no worktree';
  var parts = [escapeHtml(g.branch || 'detached')];
  var n = (g.files || []).length;
  if (n) parts.push(n + ' dirty');
  if (g.ahead) parts.push(g.ahead + ' ahead');
  if (g.merged) parts.push('merged');
  return parts.join(' · ');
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
  var label, icon = ICON_PLUS, text = (entry.reason || '').trim();
  if (entry.action === 'TASK_UPDATED') {
    var reopened = (entry.changes || {}).status === 'EXPLORING';
    var what = changeText(entry);
    label = who + (reopened ? ' reopened the task' + (what ? ' · ' + escapeHtml(what) : '') : ' set ' + escapeHtml(what));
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

