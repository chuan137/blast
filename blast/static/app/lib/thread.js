// An item's thread (docs/design/item-threads.md): its brief, each agent turn, each person's reply,
// in board order, and what the thread view and its composer offer. Pure functions of the data the
// server sends: the item's state comes from the server (items_view); the rest is read off the
// records that carry the item key.

import { entriesOf, eventsOf, itemsOf, itemByKey, entryFiles, storyState, runModelName, itemActions } from './board.js';
import { escapeHtml, splitSummary, cleanLead } from './text.js';
import { fmtClock, plural } from './format.js';

// Roles whose items direct the task: they take no replies (core refuses them).
export const DIRECTOR_ROLES = { planner: 1 };

// What a person writes on an item; never part of an agent's turn.
const PERSON_ACTIONS = { HUMAN_REPLY: 1, RETRY: 1, APPROVE: 1, DROP: 1, HOLD: 1, RELEASE: 1 };

const bySeq = (a, b) => (a.seq || 0) - (b.seq || 0);

export function shortSession(sid) { return sid ? String(sid).slice(0, 8) : ''; }

// The records that carry the item key, in board order: its ITEM, runs (AGENT_STARTED and their
// AGENT_FINISHED), REPORT / BLOCKED / ASK / notes, replies, RETRY, APPROVE, and a DROP naming it.
export function itemRecords(task, key) {
  const out = [], starts = {};
  eventsOf(task).forEach(function(e) {
    if (e.action === 'AGENT_STARTED' && e.item === key) { starts[e.id] = 1; out.push(e); }
  });
  eventsOf(task).forEach(function(e) {
    if (e.action === 'AGENT_FINISHED' && starts[e.started]) out.push(e);
  });
  entriesOf(task).forEach(function(e) {
    if (e.action === 'ITEM' ? e.key === key : e.action === 'DROP' ? (e.keys || []).indexOf(key) !== -1 : e.item === key) out.push(e);
  });
  return out.sort(bySeq);
}

// The HUMAN_REPLY a reply turn answers (work.reply; work.answer on old boards), or null.
export function replyOfStart(start) {
  const w = (start && start.work) || {};
  return w.reply || w.answer || null;
}

// "Retries exhausted" BLOCKED the scheduler writes once automatic restarts ran out.
export function isRestartsExhausted(e) {
  return e.action === 'BLOCKED' && e.author === 'blast' && /^Retries exhausted/.test(String(e.reason || e.summary || ''));
}

function lastAction(list, action) {
  for (let i = list.length - 1; i >= 0; i--) if (list[i].action === action) return list[i];
  return null;
}

function turnModel(start, finish, records, n) {
  const data = (finish && finish.data) || {};
  const report = lastAction(records, 'REPORT'), blocked = lastAction(records, 'BLOCKED'), ask = lastAction(records, 'ASK');
  const failure = finish && finish.outcome && finish.outcome !== 'ok'
    ? { outcome: finish.outcome, subtype: data.subtype || '', result: typeof data.result === 'string' ? data.result : '' } : null;
  const reply = replyOfStart(start);
  const outcome = !finish ? 'running' : report ? 'done' : ask ? 'asked' : blocked ? 'blocked' : failure ? failure.outcome : 'ran';
  return {
    n: n, id: start.id, start: start, finish: finish, records: records,
    sid: (finish && finish.session_id) || start.session_id || '', resumed: !!start.resumed, cwd: start.cwd || '',
    reply: reply, kind: reply ? 'reply' : n === 1 ? 'first' : 'restart',
    role: start.role || '', author: start.author || start.role || 'agent',
    model: runModelName({ models: data.models, model: start.model }),
    ts: start.timestamp || 0, secs: finish && finish.timestamp && start.timestamp ? Math.round(finish.timestamp - start.timestamp) : null,
    cost: finish && typeof finish.cost_usd === 'number' ? finish.cost_usd : null,
    report: report, blocked: blocked, ask: ask, failure: failure, git: data.git || null,
    resumeFailed: !!(failure && failure.subtype === 'resume_failed'),
    notes: records.filter(function(r) { return r !== report && r !== blocked && r !== ask; }),
    outcome: outcome,
  };
}

// The thread, grouped: { brief, turns, replies, blocks } where blocks are in board order:
//   { kind: 'session', turn, label }      before every turn after the first: resumed or new session
//   { kind: 'turn', turn, folded }        one run; all but the latest fold to one line
//   { kind: 'reply', e, parts, pending, queued }
//   { kind: 'exhausted', e }              restarts ran out (the harness BLOCKED)
//   { kind: 'record', e }                 a REPORT / BLOCKED / ASK / note written outside a run
//   { kind: 'event', e, label }           RETRY, APPROVE, DROP
// A record written while a run is open belongs to that turn, except what a person writes: a reply
// written during a run is its own block after the turn (it is queued).
export function itemThread(task, key) {
  const recs = itemRecords(task, key);
  const brief = recs.find(function(r) { return r.action === 'ITEM'; }) || null;
  const finishes = {};
  recs.forEach(function(r) { if (r.action === 'AGENT_FINISHED' && typeof r.started === 'string' && !finishes[r.started]) finishes[r.started] = r; });
  const runs = recs.filter(function(r) { return r.action === 'AGENT_STARTED'; })
    .map(function(s) { return { start: s, finish: finishes[s.id] || null, records: [] }; });
  const loose = [];
  recs.forEach(function(r) {
    if (r.action === 'ITEM' || r.action === 'AGENT_STARTED' || r.action === 'AGENT_FINISHED') return;
    if (!PERSON_ACTIONS[r.action] && !isRestartsExhausted(r)) {
      const run = runs.find(function(x) { return r.seq > x.start.seq && (!x.finish || r.seq < x.finish.seq); });
      if (run) { run.records.push(r); return; }
    }
    loose.push(r);
  });
  const turns = runs.map(function(x, i) { return turnModel(x.start, x.finish, x.records, i + 1); });
  const lastTurn = turns[turns.length - 1] || null;

  const blocks = [];
  turns.forEach(function(t, i) {
    if (i > 0) {
      const prev = turns[i - 1];
      const same = t.resumed && t.sid && t.sid === prev.sid;
      const what = t.resumeFailed || !t.sid ? 'no session could be resumed'
        : (same ? 'resumed session ' : 'new session ') + shortSession(t.sid);
      blocks.push({ kind: 'session', seq: t.start.seq, turn: t,
        label: 'turn ' + t.n + ' · ' + what + (t.kind === 'restart' ? ' · automatic restart' : '') });
    }
    blocks.push({ kind: 'turn', seq: t.start.seq, turn: t, folded: i < turns.length - 1 });
  });
  const replies = [];
  loose.forEach(function(e) {
    if (e.action === 'HUMAN_REPLY') {
      const accepting = !e.reject;
      const pending = accepting && (!lastTurn || e.seq > lastTurn.start.seq);
      const queued = pending && !!lastTurn && (!lastTurn.finish || lastTurn.finish.seq > e.seq);
      const b = { kind: 'reply', seq: e.seq, e: e, text: e.text || e.summary || '', parts: parseReply(e.text || e.summary || ''),
        fresh: !!e.fresh, refs: e.refs || [], reject: !!e.reject, pending: pending, queued: queued };
      replies.push(b);
      blocks.push(b);
    } else if (isRestartsExhausted(e)) {
      blocks.push({ kind: 'exhausted', seq: e.seq, e: e });
    } else if (PERSON_ACTIONS[e.action]) {
      const who = e.author || 'a person';
      const label = e.action === 'RETRY' ? who + ' retried the item'
        : e.action === 'APPROVE' ? who + ' approved the item'
        : e.action === 'DROP' ? who + ' dropped the item' : who + ' ' + String(e.action).toLowerCase();
      blocks.push({ kind: 'event', seq: e.seq, e: e, label: label, text: String(e.prompt || e.reason || '').trim() });
    } else {
      blocks.push({ kind: 'record', seq: e.seq, e: e });
    }
  });
  // A turn's divider sits right before it; ties (same seq) keep that order
  blocks.forEach(function(b, i) { b.n = i; });
  blocks.sort(function(a, b) { return ((a.seq || 0) - (b.seq || 0)) || (a.n - b.n); });
  return { key: key, brief: brief, turns: turns, replies: replies, blocks: blocks };
}

// A pending reply reads as "queued" while a run is open, else "waiting for its turn"; a reply a
// REPORT or BLOCKED written outside a run settled reads as nothing.
export function pendingLabel(reply, it) {
  if (!reply.pending || !it || it.role === 'human') return '';
  if (reply.queued && it.state === 'running') return 'queued · runs after this turn';
  if (it.state === 'ready' || it.state === 'waiting' || it.state === 'running') return 'waiting for its turn';
  return '';
}

// Turns and replies on each item, for the "N messages" links: { key: { turns, replies, queued } }.
// pending: accepting replies since the item's last run started (or ever, if it never ran);
// queued: those of them written while that run is still open.
// Per item: turns, replies (people's), answers (turns after the first reply: an agent answering), pending and
// queued replies, the people who replied (in order), when the conversation last moved (lastTs), and
// `count`: the thread's replies, people's plus agents' answers. The item's first run is not a reply,
// so an item that only ran has no conversation (count 0).
export function threadCounts(task) {
  const out = {}, last = {}, finished = {};
  const roleOf = {};
  itemsOf(task).forEach(function(it) { roleOf[it.key] = it.role; });
  itemsOf(task).forEach(function(it) { out[it.key] = { turns: 0, replies: 0, answers: 0, pending: 0, queued: 0, count: 0, people: [], lastTs: 0 }; });
  eventsOf(task).forEach(function(e) { if (e.action === 'AGENT_FINISHED' && e.started) finished[e.started] = 1; });
  entriesOf(task).filter(function(e) { return e.action === 'HUMAN_REPLY' && out[e.item]; })
    .concat(eventsOf(task).filter(function(e) { return e.action === 'AGENT_STARTED' && out[e.item]; }))
    .sort(bySeq).forEach(function(r) {
      const c = out[r.item];
      if (r.action === 'AGENT_STARTED') {
        c.turns++; c.queued = 0; c.pending = 0; last[r.item] = r;
        if (c.replies) { c.answers++; c.lastTs = Math.max(c.lastTs, r.timestamp || 0); }
        return;
      }
      c.replies++;
      // a question's reply written before replies stayed open was its answer, not a turn of a conversation
      if (roleOf[r.item] === 'human' && !r.open && !r.reject) c.answered = 1;
      c.lastTs = Math.max(c.lastTs, r.timestamp || 0);
      const who = r.author || 'human';
      if (c.people.indexOf(who) === -1) c.people.push(who);
      if (r.reject) return;
      c.pending++;
      if (last[r.item] && !finished[last[r.item].id]) c.queued++;
    });
  Object.keys(out).forEach(function(k) {
    if (last[k] && finished[last[k].id]) out[k].queued = 0;  // that run ended: nothing waits on it any more
    out[k].count = out[k].replies + out[k].answers - (out[k].answered || 0);
  });
  return out;
}

// ---- Header -------------------------------------------------------------------------------------

export const STATE_LABEL = {
  blocked: 'blocked · needs your reply', running: 'working', done: 'done', dropped: 'dropped',
  ready: 'ready', waiting: 'waiting',
};

function shellArg(s) { return /^[A-Za-z0-9_\/.@%+=:,-]+$/.test(s) ? s : "'" + String(s).replace(/'/g, "'\\''") + "'"; }

// `cd <cwd> && claude --resume <sid>` for a run record, or '' without a session.
export function runResumeCommand(run) {
  if (!run || !run.session_id) return '';
  return (run.cwd ? 'cd ' + shellArg(run.cwd) + ' && ' : '') + 'claude --resume ' + run.session_id;
}

// `cd <cwd> && claude --resume <sid>` for the item's latest session, or '' without one.
export function resumeCommand(thread) {
  for (let i = thread.turns.length - 1; i >= 0; i--) {
    const t = thread.turns[i];
    if (t.sid && !t.resumeFailed) return (t.cwd ? 'cd ' + shellArg(t.cwd) + ' && ' : '') + 'claude --resume ' + t.sid;
  }
  return '';
}

// The status line under a question's thread: where the conversation with the agent stands.
export function questionStatus(it, thread) {
  if (it.state === 'done') return { tone: 'done', text: 'Resolved' };
  if (it.state === 'dropped') return { tone: 'off', text: 'Dropped' };
  const turns = (thread && thread.turns) || [], last = turns[turns.length - 1] || null;
  if (last && !last.finish) return { tone: 'working', text: 'Unresolved · agent session working…' };
  const replies = ((thread && thread.replies) || []).filter(function(r) { return !r.reject; });
  const lastReply = replies[replies.length - 1] || null;
  if (lastReply && (!last || lastReply.seq > last.start.seq)) {
    return { tone: 'open', text: 'Unresolved · no agent is working on it · resume the session to answer your reply' };
  }
  return { tone: 'open', text: 'Unresolved · awaiting your reply' };
}

export function itemStateLabel(it) {
  if (it.waits_for === 'answer') return it.question ? 'asks you' : 'needs your answer';
  if (it.waits_for === 'approval') return 'needs your approval';
  return STATE_LABEL[it.state] || it.state || '';
}

// The item header: { title, role, state, label, mark, meta: '2 turns · $0.981 · session 7f3a9c21', session, command }
export function itemHeader(task, it, thread) {
  let cost = 0, priced = false, session = '';
  thread.turns.forEach(function(t) {
    if (t.cost !== null) { cost += t.cost; priced = true; }
    if (t.sid && !t.resumeFailed) session = t.sid;
  });
  const meta = [plural(thread.turns.length, 'turn')];
  if (priced) meta.push('$' + cost.toFixed(3));
  if (session) meta.push('session ' + shortSession(session));
  const st = storyState(it);
  return {
    key: it.key, title: it.title || it.key, role: it.role || 'agent', state: st, label: itemStateLabel(it),
    meta: meta.join(' · '), cost: priced ? cost : null, session: session, command: resumeCommand(thread),
  };
}

// The brief: the item's target and success criterion as one text, who planned it and when.
export function briefText(it, brief) {
  const p = it.payload;
  let target = '', success = '';
  if (typeof p === 'string') target = p;
  else if (p && typeof p === 'object') { target = p.target || p.prompt || ''; success = p.success || ''; }
  const text = [target || it.title || it.key, success ? 'Success: ' + success : ''].filter(Boolean).join(' ');
  return { text: text, author: (brief && brief.author) || '', ts: (brief && brief.timestamp) || 0 };
}

// ---- Composer -----------------------------------------------------------------------------------

// Whether the item takes a reply here and which buttons its state allows, in the order they are
// drawn (the primary one last). { visible, reason, placeholder, buttons: [{ act, label, kind, title }] }
// act: reply | fresh | session | drop | approve | reject. 'session' copies `command`.
export function composerModel(task, it, thread) {
  if (!it) return { visible: false, reason: '', buttons: [] };
  if (task.status !== 'EXPLORING') return { visible: false, reason: 'The task is closed: it takes no replies.', buttons: [] };
  if (it.state === 'dropped') return { visible: false, reason: 'This item is dropped.', buttons: [] };
  if (DIRECTOR_ROLES[it.role]) return { visible: false, reason: "The planner's item takes no replies: message the planner from the timeline.", buttons: [] };
  const human = it.role === 'human';
  if (human && it.state === 'done') return { visible: false, reason: 'Answered.', buttons: [] };
  const ran = !!(thread && thread.turns.length);
  const command = thread ? resumeCommand(thread) : '';
  const b = [];
  if (it.state !== 'done') b.push({ act: 'drop', label: 'Drop', kind: 'ghost', title: 'Drop the item (the text is the reason)' });
  if (human && it.state !== 'done') b.push({ act: 'resolve', label: 'Resolve', kind: '', title: 'Close the question: the work after it may go on' });
  if (it.waits_for === 'approval' || human) b.push({ act: 'reject', label: 'Reject', kind: '', title: 'Block the item with the text as the reason' });
  if (ran && !human) b.push({ act: 'fresh', label: 'Start fresh', kind: '', title: 'Reply in a new session instead of resuming the last one' });
  if (command && it.state !== 'running' && it.state !== 'ready') b.push({ act: 'session', label: 'Open session', kind: '', title: 'Copy: ' + command, command: command });
  if (it.waits_for === 'approval') {
    b.push({ act: 'reply', label: 'Reply', kind: '', title: 'Add to the brief' });
    b.push({ act: 'approve', label: 'Approve', kind: 'primary', title: 'Let the item start' });
  } else {
    b.push({ act: 'reply', label: 'Reply', kind: 'primary',
      title: it.state === 'running' ? 'Queued: runs after this turn' : ran ? 'Resume the session with this reply' : 'The first run reads it' });
  }
  const placeholder = human ? 'Your answer…'
    : it.waits_for === 'approval' ? 'A note for the brief, or the reason to reject…'
    : it.waits_for === 'answer' ? 'Answer the question…'
    : it.state === 'blocked' ? 'Reply to clear the block…'
    : it.state === 'done' ? 'Follow up: the item reopens…'
    : it.state === 'running' ? 'Reply: queued until this turn ends…'
    : ran ? 'Reply: the next turn reads it…'
    : 'Add to the brief…';
  return { visible: true, reason: '', placeholder: placeholder, buttons: b };
}

// How a turn's outcome reads in a thread.
export const OUTCOME_WORD = { done: 'report', asked: 'asked', blocked: 'blocked', running: 'working', ran: 'ended without a report' };

// The request for a composer button: { endpoint, body } for POST /api/items/<endpoint>, or null when
// the button needs text it does not have. 'session' sends nothing.
export function composerRequest(act, text) {
  text = String(text || '').trim();
  if (act === 'reply') return text ? { endpoint: 'reply', body: { summary: text } } : null;
  if (act === 'fresh') return text ? { endpoint: 'reply', body: { summary: text, fresh: true } } : null;
  if (act === 'reject') return text ? { endpoint: 'reject', body: { reason: text } } : null;
  if (act === 'drop') return { endpoint: 'drop', body: { reason: text || 'dropped from the dashboard' } };
  if (act === 'approve') return { endpoint: 'approve', body: {} };
  if (act === 'resolve') return { endpoint: 'resolve', body: {} };
  return null;
}

// A quote is a `>` block whose first line is its source: `> [[refs/x.md]] · L12–14`.
// quote: { source, lines?, text }
export function quoteBlock(quote) {
  const src = '[[' + quote.source + ']]' + (quote.lines ? ' · ' + quote.lines : '');
  return ['> ' + src].concat(String(quote.text || '').replace(/\s+$/, '').split('\n').map(function(l) { return '> ' + l; })).join('\n');
}

export function quoteLabel(quote) {
  return String(quote.source).split('/').pop() + (quote.lines ? ' · ' + quote.lines : '');
}

// What the composer sends: the quote first, then what was typed.
export function composeText(text, quote) {
  text = String(text || '').trim();
  if (!quote) return text;
  return quoteBlock(quote) + (text ? '\n\n' + text : '');
}

// Reply text as parts: { kind: 'text', text } and { kind: 'quote', src, text } (a `>` block; its first
// line is the source when it is a [[ref]]).
export function parseReply(text) {
  const parts = [];
  let buf = [], quote = null;
  const flushText = function() { const t = buf.join('\n').trim(); if (t) parts.push({ kind: 'text', text: t }); buf = []; };
  const flushQuote = function() {
    if (!quote) return;
    let src = '';
    const m = /^\[\[([^\]]+)\]\](.*)$/.exec(quote[0] || '');
    if (m) { src = m[1] + m[2]; quote = quote.slice(1); }
    parts.push({ kind: 'quote', src: src.trim(), text: quote.join('\n').trim() });
    quote = null;
  };
  String(text || '').split('\n').forEach(function(line) {
    const q = /^\s*>\s?(.*)$/.exec(line);
    if (q) { flushText(); (quote = quote || []).push(q[1]); }
    else { flushQuote(); buf.push(line); }
  });
  flushQuote(); flushText();
  return parts;
}

// Reply text as HTML: escaped, `code`, and the tokens core records as refs (@KEY of an item of the
// task, [[ref]]) marked.
export function renderReplyText(text, keys) {
  const known = {};
  (keys || []).forEach(function(k) { known[k] = 1; });
  return escapeHtml(text)
    .replace(/`([^`\n]+)`/g, '<code>$1</code>')
    .replace(/\[\[([^\]\n]+)\]\]/g, '<span class="th-ref">[[$1]]</span>')
    .replace(/(^|[\s(])@([A-Za-z0-9_.@-]*[A-Za-z0-9_])/g, function(m, pre, k) { return known[k] ? pre + '<span class="th-ref">@' + k + '</span>' : m; })
    .replace(/\n/g, '<br>');
}

// The completion token the caret is in: { trigger: '@' | '#' | '[[', query, start, end } or null.
export function tokenAt(text, caret) {
  const before = String(text).slice(0, caret);
  let m = /\[\[([^\]\n]*)$/.exec(before);
  if (m) return { trigger: '[[', query: m[1], start: caret - m[1].length - 2, end: caret };
  m = /(^|[\s(])([@#])([^\s@#()]*)$/.exec(before);
  if (m) return { trigger: m[2], query: m[3], start: caret - m[3].length - 1, end: caret };
  return null;
}

// Candidates for a token, from the page's data (no request): '@' the task's items, '#' its records
// (board ids such as t14.3 that `blast bb ref` resolves), '[[' its refs and the listed files.
// [{ value (what replaces the token), label, hint }]
export function completionCandidates(task, files, trigger, query, limit) {
  limit = limit || 8;
  const q = String(query || '').toLowerCase();
  let all = [];
  if (trigger === '@') {
    all = itemsOf(task).map(function(it) { return { value: '@' + it.key, label: it.key, hint: it.title || '' }; });
  } else if (trigger === '#') {
    all = entriesOf(task).filter(function(e) { return e.id && e.action !== 'ITEM'; }).reverse().map(function(e) {
      return { value: e.id, label: e.id, hint: (e.action || '').toLowerCase() + ' · ' + splitSummary(cleanLead(String(e.summary || e.reason || e.text || ''))).head };
    });
  } else if (trigger === '[[') {
    const seen = {};
    all = Object.keys(files || {}).concat(task.files || []).filter(function(k) {
      if (seen[k]) return false;
      seen[k] = 1;
      return true;
    }).map(function(k) { return { value: '[[' + k + ']]', label: k, hint: '' }; });
  }
  const scored = all.map(function(c, i) {
    const l = c.label.toLowerCase(), h = c.hint.toLowerCase();
    const s = !q ? 1 : l.indexOf(q) === 0 ? 0 : l.indexOf(q) !== -1 ? 1 : h.indexOf(q) !== -1 ? 2 : -1;
    return { c: c, s: s, i: i };
  }).filter(function(x) { return x.s !== -1; });
  scored.sort(function(a, b) { return (a.s - b.s) || (a.i - b.i); });
  return scored.slice(0, limit).map(function(x) { return x.c; });
}

// Replace the token with a candidate's value, plus a space: { text, caret }.
export function applyCompletion(text, token, value) {
  const after = String(text).slice(token.end);
  const sep = /^\s/.test(after) ? '' : ' ';
  const head = String(text).slice(0, token.start) + value + sep;
  return { text: head + after, caret: head.length };
}

// ---- The right panel ----------------------------------------------------------------------------

// Items that wait on a person: asked, waiting for approval, blocked.
export function needsYou(task) {
  return itemsOf(task).filter(function(it) {
    return it.state !== 'dropped' && (it.waits_for || it.state === 'blocked') && !DIRECTOR_ROLES[it.role];
  });
}

export function needsYouModel(task) {
  const its = needsYou(task);
  if (!its.length || task.status !== 'EXPLORING') return null;
  return { count: its.length, label: plural(its.length, 'item') + (its.length === 1 ? ' waits' : ' wait') + ' for your reply',
    items: its.map(function(it) { return { key: it.key, title: it.title || it.key }; }) };
}

// The main timeline, compact: a "Plan" line per planner report, then two lines per work item.
// [{ kind: 'plan', key, text } | { kind: 'item', key, title, role, st, mark, meta, preview, tone, count, open }]
export function compactTimeline(task, openKey) {
  const counts = threadCounts(task);
  const its = itemsOf(task);
  const lastTs = {};
  entriesOf(task).concat(eventsOf(task)).forEach(function(e) {
    if (typeof e.item === 'string' && typeof e.timestamp === 'number') lastTs[e.item] = Math.max(lastTs[e.item] || 0, e.timestamp);
  });
  const title = function(k) { const i = itemByKey(task, k); return i ? i.title || k : k; };
  return its.filter(function(it) { return it.state !== 'dropped' || it.key === openKey; }).map(function(it) {
    const c = counts[it.key] || { count: 0, queued: 0 };
    if (DIRECTOR_ROLES[it.role] && it.key !== openKey) {
      return { kind: 'plan', key: it.key, text: it.result || it.title || it.key, st: storyState(it) };
    }
    const st = storyState(it);
    let preview = '', tone = '';
    if (it.role === 'human' && it.waits_for) { /* flagged on the row: it asks you */ }
    else if (it.waits_for === 'answer' && it.question) { preview = 'Asks: ' + it.question; tone = 'amber'; }
    else if (it.waits_for === 'approval') { preview = 'Starts once a person approves it'; tone = 'amber'; }
    else if (c.queued) preview = plural(c.queued, 'reply') + ' queued · runs after this turn';
    else if (c.pending && (it.state === 'ready' || it.state === 'waiting')) preview = plural(c.pending, 'reply') + ' waiting for its turn';
    else if (it.result) { preview = it.result; tone = st === 'blocked' ? 'amber' : ''; }
    else if (it.state === 'waiting') {
      const left = (it.after || []).filter(function(k) { const d = itemByKey(task, k); return !d || d.state !== 'done'; });
      preview = left.length ? 'waits for ' + left.map(title).join(', ') : 'waiting';
    } else if (it.state === 'ready') preview = 'ready to start';
    const meta = st === 'running' ? 'working' : st === 'planned' ? (it.state === 'ready' ? 'ready' : 'planned')
      : lastTs[it.key] ? fmtClock(lastTs[it.key]) : '';
    return {
      // a question is the agent's to the person: no 'human' role pill
      kind: 'item', key: it.key, title: it.title || it.key, role: it.role === 'human' ? '' : it.role || 'agent', st: st, meta: meta,
      preview: preview.replace(/`/g, ''), tone: tone, count: c.count, open: it.key === openKey,
      question: it.role === 'human',  // its marker is the question badge: ? while open, ✓ once resolved
    };
  });
}

// Files the thread produced or cites: each turn's report refs, the item's diff, the refs its
// replies quote or name. [{ path, from, diff }]
export function threadArtifacts(it, thread) {
  const out = [], seen = {};
  const add = function(path, from, diff) {
    if (!path || seen[path]) return;
    seen[path] = 1;
    out.push({ path: path, from: from, diff: !!diff });
  };
  thread.turns.slice().reverse().forEach(function(t) {
    [t.report, t.blocked, t.ask].forEach(function(e) {
      if (e) entryFiles(e).forEach(function(f) { if (!f.modified) add(f.path, 'turn ' + t.n); });
    });
  });
  const g = it.git;
  if (g && g.diff_ref) add(g.diff_ref, '+' + (g.added || 0) + ' −' + (g.deleted || 0), true);
  thread.replies.forEach(function(r) {
    r.parts.forEach(function(p) { if (p.kind === 'quote' && p.src) add(p.src.split(' · ')[0], 'quoted'); });
    r.refs.forEach(function(ref) { if (typeof ref === 'string' && ref[0] !== '@') add(ref, 'cited'); });
  });
  return out;
}

// The one line a folded turn shows: its outcome's headline.
export function turnHeadline(t) {
  const e = t.report || t.blocked || t.ask;
  const raw = e ? (e.action === 'ASK' ? e.question || e.summary : e.reason || e.summary) : t.failure ? t.failure.result || t.failure.subtype : '';
  return splitSummary(String(raw || '').trim()).head;
}

// ---- Route ----------------------------------------------------------------------------------------

// `#<task>/<item>` opens an item's thread view; `#<task>` names a task. { task, item } or null.
export function parseItemRoute(hash) {
  const h = String(hash || '').replace(/^#/, '');
  if (!h) return null;
  const i = h.indexOf('/');
  try {
    const task = decodeURIComponent(i === -1 ? h : h.slice(0, i));
    const item = i === -1 ? '' : decodeURIComponent(h.slice(i + 1));
    return task ? { task: task, item: item || null } : null;
  } catch (e) {
    return null;
  }
}

export function itemRoute(taskId, key) {
  return '#' + encodeURIComponent(taskId) + (key ? '/' + encodeURIComponent(key) : '');
}
