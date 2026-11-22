// An item's thread (docs/design/item-threads.md): its brief, each agent turn, each person's reply,
// in board order, and what the thread view and its composer offer. Pure functions of the data the
// server sends: the item's state comes from the server (items_view); the rest is read off the
// records that carry the item key.

import { entriesOf, eventsOf, itemsOf, itemByKey, entryFiles, storyState, runModelName, itemActions, planCost } from './board.js';
import { escapeHtml, splitSummary, cleanLead, renderRich } from './text.js';
import { fmtClock, plural } from './format.js';

export function formShowVal(v) { return Array.isArray(v) ? v.join(', ') : typeof v === 'object' && v ? JSON.stringify(v) : String(v); }
export function formTone(k, v) {
  if (k === 'verdict') return v === 'pass' ? 'pass' : v === 'fail' ? 'fail' : '';
  if (k === 'recommendation') return v === 'stop' || v === 'rework' ? 'warn' : '';
  return '';
}

// Roles whose items direct the task: they take no replies (core refuses them).
export const DIRECTOR_ROLES = { planner: 1 };

// What a person writes on an item; never part of an agent's turn.
const PERSON_ACTIONS = { HUMAN_REPLY: 1, RETRY: 1, APPROVE: 1, RESOLVE: 1, DROP: 1, HOLD: 1, RELEASE: 1 };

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

// A comment turn (work.kind 'comment'): the agent answers a person's reply in a question's thread with one
// comment. It is not a run of the item: its result is the comment.
export function isCommentStart(start) {
  return !!(start && start.work && start.work.kind === 'comment');
}

// The agent's comment text and the conclusion it proposes: `<resolution>…</resolution>` is taken out of the
// body (the record is not changed). { body, resolution } ('' when it proposes none; the last tag wins).
export function extractResolution(text) {
  const src = String(text || '');
  let resolution = '';
  const body = src.replace(/<resolution>([\s\S]*?)<\/resolution>/gi, function(m, inner) { resolution = inner.trim(); return ''; });
  return { body: body.replace(/\n{3,}/g, '\n\n').trim(), resolution: resolution };
}

// The first non-empty line of a comment, quotes skipped.
export function firstLine(text) {
  const lines = String(text || '').split('\n');
  for (let i = 0; i < lines.length; i++) {
    const l = lines[i].trim();
    if (l && l[0] !== '>') return l.replace(/`/g, '');
  }
  return '';
}

// An agent's comment on the board: the HUMAN_REPLY the runner writes after a comment turn (agent: true, mode
// comment; `started` names the turn, `resolution` is its suggestion for the person's form).
export function isAgentReply(e) { return !!e && e.action === 'HUMAN_REPLY' && !!e.agent; }

// A comment turn as a thread block: running, a comment (ok), or failed (outcome, subtype). The comment is the
// agent's REPLY record; a board from before that record is read the old way, from the run's result (read-only).
function commentModel(start, finish, n, reply) {
  const data = (finish && finish.data) || {};
  const legacy = !reply && typeof data.result === 'string' ? data.result.trim() : '';
  const ok = !!reply || (!!finish && finish.outcome === 'ok' && !!legacy);
  const x = reply ? { body: String(reply.summary || reply.text || '').trim(), resolution: String(reply.resolution || '').trim() }
    : ok ? extractResolution(legacy) : { body: '', resolution: '' };
  const failed = !!finish && !ok;
  return {
    n: n, id: start.id, start: start, finish: finish, reply: replyOfStart(start), written: reply || null,
    author: start.role || start.author || 'agent', ts: reply ? reply.timestamp || 0 : finish && finish.timestamp ? finish.timestamp : start.timestamp || 0,
    startTs: start.timestamp || 0, running: !finish && !reply, ok: ok, text: x.body, resolution: x.resolution,
    failure: failed ? { outcome: finish.outcome === 'ok' ? 'empty' : finish.outcome || 'error', subtype: data.subtype || '',
      reason: finish.outcome === 'ok' ? 'the agent gave no comment' : '' } : null,
    resumeFailed: failed && data.subtype === 'resume_failed',
    cost: finish && typeof finish.cost_usd === 'number' ? finish.cost_usd : null, sid: (finish && finish.session_id) || start.session_id || '',
  };
}

// "Retries exhausted" BLOCKED the scheduler writes once automatic restarts ran out.
export function isRestartsExhausted(e) {
  return e.action === 'BLOCKED' && e.author === 'blast' && /^Retries exhausted/.test(String(e.reason || e.summary || ''));
}

function lastAction(list, action) {
  for (let i = list.length - 1; i >= 0; i--) if (list[i].action === action) return list[i];
  return null;
}

function turnModel(start, finish, records, n, afterYield) {
  const data = (finish && finish.data) || {};
  const report = lastAction(records, 'REPORT'), blocked = lastAction(records, 'BLOCKED'), ask = lastAction(records, 'ASK'),
    yieldRec = lastAction(records, 'YIELD');
  const failure = finish && finish.outcome && finish.outcome !== 'ok'
    ? { outcome: finish.outcome, subtype: data.subtype || '' } : null;
  const reply = replyOfStart(start);
  const outcome = !finish ? 'running' : report ? 'done' : yieldRec ? 'yielded' : ask ? 'asked' : blocked ? 'blocked' : failure ? failure.outcome : 'ran';
  return {
    n: n, id: start.id, start: start, finish: finish, records: records,
    sid: (finish && finish.session_id) || start.session_id || '', resumed: !!start.resumed, cwd: start.cwd || '',
    reply: reply, kind: reply ? 'reply' : afterYield ? 'resume' : n === 1 ? 'first' : 'restart',
    afterYield: afterYield || null, yieldRec: yieldRec,
    role: start.role || '', author: start.author || start.role || 'agent',
    model: runModelName({ models: data.models, model: start.model }),
    ts: start.timestamp || 0, secs: finish && finish.timestamp && start.timestamp ? Math.round(finish.timestamp - start.timestamp) : null,
    cost: finish && typeof finish.cost_usd === 'number' ? finish.cost_usd : null,
    report: report, blocked: blocked, ask: ask, failure: failure, git: data.git || null,
    resumeFailed: !!(failure && failure.subtype === 'resume_failed'),
    notes: records.filter(function(r) { return r !== report && r !== blocked && r !== ask && r !== yieldRec; }),
    outcome: outcome,
  };
}

// A finished turn that only asked (no report, block or failure): the ask is its whole outcome.
function askOnly(t) {
  return t.outcome === 'asked' && !t.report && !t.blocked && !t.failure;
}

// The thread, grouped: { brief, turns, replies, blocks } where blocks are in board order:
//   { kind: 'session', turn, label }      before a turn after the first that did not just resume the same session
//   { kind: 'turn', turn, folded }        one run; all but the latest fold to one line
//   { kind: 'reply', e, parts, pending, queued }
//   { kind: 'exhausted', e }              restarts ran out (the harness BLOCKED)
//   { kind: 'record', e }                 a REPORT / BLOCKED / ASK / note written outside a run
//   { kind: 'event', e, label }           RETRY, APPROVE, DROP
//   { kind: 'ask', e, text, author, turn } the agent's question to the person: a comment addressed to @you;
//                                         turn: the run it ended, when asking was all that run did (no turn block then)
//   { kind: 'resolved', e, who, how, note }  a person closed the thread (APPROVE, RESOLVE, or a reply with resolve)
//   { kind: 'comment', c }                a comment turn (running, ok = the agent's comment, or failed); not a turn
// A record written while a run is open belongs to that turn, except what a person writes: a reply
// written during a run is its own block after the turn (it is queued).
export function itemThread(task, key) {
  const recs = itemRecords(task, key);
  const human = (itemByKey(task, key) || {}).role === 'human';
  const brief = recs.find(function(r) { return r.action === 'ITEM'; }) || null;
  const finishes = {};
  recs.forEach(function(r) { if (r.action === 'AGENT_FINISHED' && typeof r.started === 'string' && !finishes[r.started]) finishes[r.started] = r; });
  const starts = recs.filter(function(r) { return r.action === 'AGENT_STARTED'; });
  const written = {};
  recs.forEach(function(r) { if (isAgentReply(r) && typeof r.started === 'string' && !written[r.started]) written[r.started] = r; });
  // the server's runs carry the effective (incremental) cost; a finish record may hold a legacy cumulative one
  const runCost = {};
  ((task && task.runs) || []).forEach(function(r) { if (r.started && typeof r.cost_usd === 'number') runCost[r.started] = r.cost_usd; });
  Object.keys(finishes).forEach(function(id) {
    if (typeof runCost[id] === 'number') finishes[id] = Object.assign({}, finishes[id], { cost_usd: runCost[id] });
  });
  const comments = starts.filter(isCommentStart).map(function(s, i) { return commentModel(s, finishes[s.id] || null, i + 1, written[s.id]); });
  const runs = starts.filter(function(s) { return !isCommentStart(s); })
    .map(function(s) { return { start: s, finish: finishes[s.id] || null, records: [] }; });
  const loose = [];
  recs.forEach(function(r) {
    if (r.action === 'ITEM' || r.action === 'AGENT_STARTED' || r.action === 'AGENT_FINISHED' || isAgentReply(r)) return;
    if (!PERSON_ACTIONS[r.action] && !isRestartsExhausted(r)) {
      const run = runs.find(function(x) { return r.seq > x.start.seq && (!x.finish || r.seq < x.finish.seq); });
      if (run) { run.records.push(r); return; }
    }
    loose.push(r);
  });
  // Associate any YIELD written right after a run closed (before the next run started) with that run
  for (let li = loose.length - 1; li >= 0; li--) {
    const r = loose[li];
    if (r.action !== 'YIELD') continue;
    const prevRun = runs.filter(function(x) { return x.start.seq < r.seq; }).pop();
    if (prevRun && !lastAction(prevRun.records, 'YIELD')) {
      prevRun.records.push(r);
      loose.splice(li, 1);
    }
  }
  let prevYield = null;
  const turns = runs.map(function(x, i) {
    const t = turnModel(x.start, x.finish, x.records, i + 1, prevYield);
    prevYield = t.yieldRec ? (t.yieldRec.children || []) : null;
    return t;
  });
  const lastTurn = turns[turns.length - 1] || null;
  // a reply waits for the next attempt of either kind: a run, or a comment turn (the cursor is the last attempt)
  const lastAttempt = starts[starts.length - 1] ? { start: starts[starts.length - 1], finish: finishes[starts[starts.length - 1].id] || null } : null;

  const blocks = [];
  turns.forEach(function(t, i) {
    const prev = i > 0 ? turns[i - 1] : null;
    const same = !!prev && t.resumed && !!t.sid && t.sid === prev.sid;
    // the usual case, a turn that resumed the same session, needs no divider: its head says "turn N"
    if (prev && !(same && !t.resumeFailed && t.kind !== 'restart')) {
      const what = t.resumeFailed || !t.sid ? 'no session could be resumed'
        : (same ? 'resumed session ' : 'new session ') + shortSession(t.sid);
      blocks.push({ kind: 'session', seq: t.start.seq, turn: t,
        label: 'turn ' + t.n + ' · ' + what + (t.kind === 'restart' ? ' · automatic restart' : '') });
    }
    // a turn whose only outcome is a question is drawn as that question (the ask carries the turn's meta)
    if (!askOnly(t)) blocks.push({ kind: 'turn', seq: t.start.seq, turn: t, folded: i < turns.length - 1 });
  });
  const replies = [];
  loose.forEach(function(e) {
    if (e.action === 'RESOLVE' || e.action === 'APPROVE' || (e.action === 'HUMAN_REPLY' && e.resolve)) {
      // a person closes the thread: a small line with the note (the note is `text` on all three records)
      blocks.push({ kind: 'resolved', seq: e.seq, e: e, who: e.author || 'a person', note: String(e.text || '').trim(),
        how: e.action === 'APPROVE' ? 'approved' : e.action === 'HUMAN_REPLY' ? 'answered' : 'resolved' });
    } else if (e.action === 'HUMAN_REPLY') {
      const accepting = !e.reject;
      const pending = accepting && (!lastAttempt || e.seq > lastAttempt.start.seq);
      const queued = pending && !!lastAttempt && (!lastAttempt.finish || lastAttempt.finish.seq > e.seq);
      const b = { kind: 'reply', seq: e.seq, e: e, text: e.text || e.summary || '', parts: parseReply(e.text || e.summary || ''),
        fresh: !!e.fresh, refs: e.refs || [], reject: !!e.reject, pending: pending, queued: queued };
      replies.push(b);
      blocks.push(b);
    } else if (isRestartsExhausted(e)) {
      blocks.push({ kind: 'exhausted', seq: e.seq, e: e });
    } else if (PERSON_ACTIONS[e.action]) {
      const who = e.author || 'a person';
      // a RETRY right after a comment turn retries that turn (the item itself is not blocked)
      const before = starts.filter(function(x) { return x.seq < e.seq; }).pop();
      const commentRetry = human || (before && isCommentStart(before));
      const label = e.action === 'RETRY' ? who + (commentRetry ? " retried the agent's answer" : ' retried the item')
        : e.action === 'DROP' ? who + ' dropped the item' : who + ' ' + String(e.action).toLowerCase();
      blocks.push({ kind: 'event', seq: e.seq, e: e, label: label, text: String(e.prompt || e.reason || '').trim() });
    } else if (e.action !== 'ASK' && e.action !== 'YIELD') {   // an ASK is drawn once below; YIELD is shown via its child items
      blocks.push({ kind: 'record', seq: e.seq, e: e });
    }
  });
  // the agent's questions to the person are comments in the thread, addressed to @you
  recs.forEach(function(r) {
    if (r.action !== 'ASK') return;
    const ri = runs.findIndex(function(x) { return r.seq > x.start.seq && (!x.finish || r.seq < x.finish.seq); });
    const run = ri >= 0 ? runs[ri] : null, turn = ri >= 0 ? turns[ri] : null;
    blocks.push({ kind: 'ask', seq: r.seq, e: r, text: String(r.question || r.summary || '').trim(),
      author: run ? run.start.role || run.start.author || r.author : r.author || 'agent',
      turn: turn && askOnly(turn) && turn.ask === r ? turn : null,
      // the item's diff is one file each run rewrites: a later turn that shows it shows the newer version
      git: turn && turn.git && !turns.some(function(u) { return u.n > turn.n && u.git && u.git.diff_ref === turn.git.diff_ref; }) ? turn.git : null });
  });
  comments.forEach(function(c) {
    // the one a person can still act on: the last, and not already retried
    c.latest = c === comments[comments.length - 1] && !loose.some(function(r) { return r.action === 'RETRY' && r.seq > c.start.seq; });
    blocks.push({ kind: 'comment', seq: c.finish ? c.finish.seq : c.start.seq, c: c });
  });
  // A turn's divider sits right before it; ties (same seq) keep that order
  blocks.forEach(function(b, i) { b.n = i; });
  blocks.sort(function(a, b) { return ((a.seq || 0) - (b.seq || 0)) || (a.n - b.n); });
  const lastComment = comments[comments.length - 1] || null;
  // a RETRY after the last comment turn made it due again: the failure line has nothing left to offer
  const retried = !!lastComment && loose.some(function(r) { return r.action === 'RETRY' && r.seq > lastComment.start.seq; });
  const okComments = comments.filter(function(c) { return c.ok; });
  const lastAsk = blocks.filter(function(b) { return b.kind === 'ask'; }).pop();
  // the closing record is grouped into the thread for display (the Resolved line); whether the thread
  // is resolved comes from the stored fold (item.resolved), not from re-reading the records
  const resolvedBlock = blocks.filter(function(b) { return b.kind === 'resolved' && (!lastAsk || b.seq > lastAsk.seq); }).pop() || null;
  const it = itemByKey(task, key);
  const resolved = (it && it.resolved) ? resolvedBlock : null;
  // The card (what the item itself produced) and the discussion (what people and the agent said after).
  // Primary turns: the runs before any person's reply; the last of them is the card's output, the earlier
  // ones are its prior attempts. A turn after a reply is part of the discussion.
  const personReplies = replies.filter(function(r) { return !r.e.agent; });
  // an old board's question was closed by one plain (not open) reply: that is the card's answer, not a comment
  const legacyAnswer = human ? personReplies.filter(function(r) { return !r.e.open && !r.reject && !r.e.resolve; }).pop() || null : null;
  const firstReply = personReplies.filter(function(r) { return r !== legacyAnswer; })[0] || null;
  const primary = turns.filter(function(t) { return !askOnly(t) && (!firstReply || t.start.seq < firstReply.seq); });
  const primaryTurn = primary[primary.length - 1] || null;
  const priorAttempts = primary.slice(0, -1).filter(function(t) { return !t.yieldRec; });
  const yieldTurns = primary.slice(0, -1).filter(function(t) { return !!t.yieldRec; });
  const inCard = {};
  primary.forEach(function(t) { inCard[t.n] = 1; });
  // a human item's report written outside a run (the form's Submit) is its output too
  const reportRec = human ? blocks.filter(function(b) { return b.kind === 'record' && b.e.action === 'REPORT'; }).pop()
    || null : !primaryTurn ? blocks.filter(function(b) { return b.kind === 'record' && b.e.action === 'REPORT' && (!firstReply || b.seq < firstReply.seq); }).pop() || null : null;
  // a REPORT / BLOCKED written outside a run before any person's reply is the item's own result, not a message
  const ownRecord = function(b) {
    return b.kind === 'record' && (b.e.action === 'REPORT' || b.e.action === 'BLOCKED') && (!firstReply || b.seq < firstReply.seq);
  };
  const discussionBlocks = blocks.filter(function(b) {
    if (b === legacyAnswer || b === reportRec || ownRecord(b)) return false;
    if (b.kind === 'turn') return !inCard[b.turn.n];
    if (b.kind === 'session') return !inCard[b.turn.n];
    return true;
  });
  // Direct child work items (yielded under this item) appear in the subthread stream as standalone item cards,
  // interleaved chronologically alongside human replies and agent comments.
  const allEntries = entriesOf(task), allEvents = eventsOf(task);
  const childItems = itemsOf(task).filter(function(c) {
    if (!c || c.parent !== key || c.key === key) return false;
    if (c.state === 'dropped') {
      const ran = ((task && task.runs) || []).some(function(r) { return r && r.item === c.key; });
      const blk = allEntries.some(function(e) { return e.item === c.key && e.action === 'BLOCKED'; });
      if (!ran && !blk) return false;
    }
    return true;
  });
  childItems.forEach(function(c) {
    const rec = allEntries.find(function(e) { return e.action === 'ITEM' && e.key === c.key; });
    const startEv = !rec ? allEvents.find(function(e) { return e.action === 'AGENT_STARTED' && e.item === c.key; }) : null;
    const seq = rec && typeof rec.seq === 'number' ? rec.seq
      : startEv && typeof startEv.seq === 'number' ? startEv.seq : Number.MAX_SAFE_INTEGER;
    const ts = (rec && rec.timestamp) || (startEv && startEv.timestamp) || c.added_at || 0;
    discussionBlocks.push({ kind: 'child', seq: seq, ts: ts, item: c });
  });
  if (childItems.length) {
    discussionBlocks.forEach(function(b, i) { b._di = i; });
    discussionBlocks.sort(function(a, b) { return ((a.seq || 0) - (b.seq || 0)) || (a._di - b._di); });
  }
  const outputSeq = primaryTurn
    ? (primaryTurn.finish && typeof primaryTurn.finish.seq === 'number' ? primaryTurn.finish.seq
      : primaryTurn.report && typeof primaryTurn.report.seq === 'number' ? primaryTurn.report.seq
      : primaryTurn.blocked && typeof primaryTurn.blocked.seq === 'number' ? primaryTurn.blocked.seq
      : primaryTurn.start.seq)
    : legacyAnswer && typeof legacyAnswer.seq === 'number' ? legacyAnswer.seq
    : reportRec && typeof reportRec.seq === 'number' ? reportRec.seq
    : Number.MAX_SAFE_INTEGER;
  const card = { primaryTurn: primaryTurn, priorAttempts: priorAttempts, yieldTurns: yieldTurns, outputSeq: outputSeq,
    output: primaryTurn ? { kind: 'turn', turn: primaryTurn }
      : legacyAnswer ? { kind: 'reply', e: legacyAnswer.e, text: legacyAnswer.text, author: legacyAnswer.e.author || '' }
      : reportRec ? { kind: 'report', e: reportRec.e, text: String(reportRec.e.summary || reportRec.e.text || '').trim(), author: reportRec.e.author || '' }
      : null };
  const discussionCount = discussionBlocks.filter(function(b) { return b.kind !== 'child' && isMessageBlock(b); }).length;
  return { resolved: resolved, key: key, brief: brief, turns: turns, replies: replies, blocks: blocks, comments: comments,
    card: card, discussionBlocks: discussionBlocks, messageCount: discussionBlocks.filter(isMessageBlock).length,
    childCount: childItems.length, discussionCount: discussionCount,
    // the comment turn in flight, the failed one that is the latest attempt, the conclusion the last agent comment proposes
    commentRunning: lastComment && lastComment.running ? lastComment : null,
    commentFailed: lastComment && lastComment.failure && !retried ? lastComment : null,
    retryWaiting: retried && !!lastComment.failure,
    proposal: okComments.length ? okComments[okComments.length - 1].resolution : '' };
}

// The messages of a thread, as its blocks show them: a run's report (or block), the agent's ask and answers, the
// people's replies, yielded child items, and the note that closes it. A comment still running or failed is no message yet.
export function isMessageBlock(b) {
  if (b.kind === 'child') return true;
  if (b.kind === 'turn') return !!(b.turn && (b.turn.report || b.turn.blocked));
  if (b.kind === 'comment') return !!b.c && !b.c.running && !b.c.failure;
  if (b.kind === 'resolved') return !!b.note;
  return b.kind === 'ask' || b.kind === 'reply' || b.kind === 'record';   // a record: a report written outside a run
}

// A pending reply reads as "queued" while a run is open, else "waiting for its turn"; a reply a
// REPORT or BLOCKED written outside a run settled reads as nothing.
export function pendingLabel(reply, it) {
  if (!reply.pending || !it || it.role === 'human' || reply.e.open) return '';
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
  const out = {}, last = {}, finished = {}, finishOf = {};
  const roleOf = {}, agentReplies = {};
  entriesOf(task).forEach(function(e) { if (isAgentReply(e) && typeof e.started === 'string') agentReplies[e.started] = e; });
  itemsOf(task).forEach(function(it) { roleOf[it.key] = it.role; });
  itemsOf(task).forEach(function(it) {
    out[it.key] = { turns: 0, replies: 0, answers: 0, pending: 0, queued: 0, count: 0, discussionCount: 0,
      children: [], childRunning: '', people: [], lastTs: 0, last: null,
      thread: roleOf[it.key] === 'human', openReplies: 0, comments: 0, closing: 0 };
  });
  eventsOf(task).forEach(function(e) { if (e.action === 'AGENT_FINISHED' && e.started) { finished[e.started] = 1; finishOf[e.started] = e; } });
  // every message of the conversation counts: the person's replies, the agent's answers, and the note that closes it
  entriesOf(task).filter(function(e) {
    return out[e.item] && !isAgentReply(e) && (e.action === 'HUMAN_REPLY' || ((e.action === 'APPROVE' || e.action === 'RESOLVE') && String(e.text || e.summary || '').trim()));
  })
    .concat(eventsOf(task).filter(function(e) { return e.action === 'AGENT_STARTED' && out[e.item]; }))
    .sort(bySeq).forEach(function(r) {
      const c = out[r.item];
      if (r.action === 'AGENT_STARTED' && isCommentStart(r)) {
        // a comment turn is an answer once it gave a comment; running or failed it is not one
        c.thread = true; c.queued = 0; c.pending = 0; last[r.item] = r;
        const w = agentReplies[r.id], f = finishOf[r.id];
        const res = w ? String(w.summary || '') : f && f.outcome === 'ok' && f.data && typeof f.data.result === 'string' ? f.data.result : '';   // old boards: the run's result
        if (res.trim()) {
          c.answers++; c.comments++; c.lastTs = Math.max(c.lastTs, (w ? w.timestamp : f.timestamp) || 0);
          c.last = { author: r.role || r.author || 'agent', person: false, text: firstLine(extractResolution(res).body) };
        }
        return;
      }
      if (r.action === 'AGENT_STARTED') {
        c.turns++; c.queued = 0; c.pending = 0; last[r.item] = r;
        if (c.replies) { c.answers++; c.lastTs = Math.max(c.lastTs, r.timestamp || 0); }
        return;
      }
      if (r.resolve || r.action === 'APPROVE' || r.action === 'RESOLVE') {
        // it closes the thread: its note is the person's last message there (a close without a note is no message)
        if (String(r.text || r.summary || '').trim()) {
          c.closing++; c.lastTs = Math.max(c.lastTs, r.timestamp || 0);
          const by = r.author || 'human';
          if (c.people.indexOf(by) === -1) c.people.push(by);
          c.last = { author: by, person: true, text: firstLine(r.text || r.summary || '') };
        }
        return;
      }
      c.replies++;
      if (r.open && !r.reject) { c.thread = true; c.openReplies++; }
      c.lastTs = Math.max(c.lastTs, r.timestamp || 0);
      const who = r.author || 'human';
      if (c.people.indexOf(who) === -1) c.people.push(who);
      if (r.reject) return;
      c.last = { author: who, person: true, text: firstLine(r.text || r.summary || '') };
      c.pending++;
      if (last[r.item] && !finished[last[r.item].id]) c.queued++;
    });
  Object.keys(out).forEach(function(k) {
    if (last[k] && finished[last[k].id]) out[k].queued = 0;  // that run ended: nothing waits on it any more
    const c = out[k];
    // the count is the thread's own: discussion messages plus yielded child items (itemThread is the single source)
    const th = itemThread(task, k);
    c.count = th.messageCount;
    c.discussionCount = th.discussionCount;
    c.children = th.discussionBlocks.filter(function(b) { return b.kind === 'child'; }).map(function(b) { return b.item; });
    th.discussionBlocks.forEach(function(b) { if (b.kind === 'child' && b.ts) c.lastTs = Math.max(c.lastTs, b.ts); });
  });
  // propagate active running child role up the parent chain so top-level cards show live progress in their footer
  const parentOf = {};
  itemsOf(task).forEach(function(it) { if (it.parent && out[it.parent]) parentOf[it.key] = it.parent; });
  itemsOf(task).forEach(function(it) {
    if (it.state !== 'running' || !parentOf[it.key]) return;
    const role = it.role || 'agent';
    for (let p = parentOf[it.key], n = 0; p && n < 50; p = parentOf[p], n++) {
      if (out[p] && !out[p].childRunning) out[p].childRunning = role;
    }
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

// The status line above a question's composer: where the conversation with the agent stands.
// ``task`` (optional) lets a waiting reply say why no turn starts: the task's budget is spent
export function questionStatus(it, thread, task) {
  const th = thread || {};
  if (it.state === 'dropped') return { tone: 'off', text: 'Dropped' };
  // an answered ask resumes on its own: say so while the item runs again (no Resolve press is needed)
  if (it.role !== 'human' && !!th.resolved && !it.waits_for && th.resolved.how !== 'approved' && (it.state === 'ready' || it.state === 'running')) {
    return { tone: 'working', text: it.state === 'running' ? 'Resumed · the item runs again with your answer' : 'Resumed · the item runs again next' };
  }
  if (it.role === 'human' ? it.state === 'done' : !!th.resolved && !it.waits_for) return { tone: 'done', text: 'Resolved' };
  if (it.role !== 'human' && !it.waits_for) return null;   // a root that stopped waiting without a resolution has no line
  if (th.commentRunning) return { tone: 'working', text: 'Unresolved · agent session working' };
  const turns = th.turns || [], last = turns[turns.length - 1] || null;
  if (last && !last.finish) return { tone: 'working', text: 'Unresolved · agent session working' };
  if (th.retryWaiting) return { tone: 'open', text: 'Unresolved · retrying: the agent answers next' };
  if (th.commentFailed) return { tone: 'open', text: 'Unresolved · the agent could not answer · retry or write again' };
  const attempt = [last && last.start, th.comments && th.comments.length ? th.comments[th.comments.length - 1].start : null]
    .filter(Boolean).sort(bySeq).pop() || null;
  const replies = (th.replies || []).filter(function(r) { return !r.reject; });
  const lastReply = replies[replies.length - 1] || null;
  if (lastReply && (!attempt || lastReply.seq > attempt.seq)) {
    if (task && task.max_cost_usd != null && planCost(task) >= Number(task.max_cost_usd)) {
      return { tone: 'open', text: 'Unresolved · budget spent: raise it and the agent answers' };
    }
    return { tone: 'open', text: 'Unresolved · your reply waits for the agent' };
  }
  return { tone: 'open', text: 'Unresolved · awaiting your reply' };
}

// The live reply-pipeline state above the composer: only what a person can act on right now, else null.
// Static states (Resolved, Dropped, awaiting your reply) are the item card's. { tone, text } | null
// ``task`` (optional) lets a waiting reply say why no turn starts: the task's budget is spent.
export function composerStatus(it, thread, task) {
  const th = thread || {};
  if (!it || it.state === 'dropped') return null;
  // an answered ask resumes on its own: say so while the item runs again (no Resolve press is needed)
  if (it.role !== 'human' && !!th.resolved && !it.waits_for && th.resolved.how !== 'approved' && (it.state === 'ready' || it.state === 'running')) {
    return { tone: 'working', text: it.state === 'running' ? 'Resumed · the item runs again with your answer' : 'Resumed · the item runs again next' };
  }
  if (it.role === 'human' && it.state === 'done') return null;
  const comments = th.comments || [];
  const root = it.role === 'human' || !!it.waits_for || comments.length > 0;
  if (!root) return null;
  const turns = th.turns || [], last = turns[turns.length - 1] || null;
  if (th.commentRunning || (last && !last.finish)) return null;   // the running turn shows its own timer
  if (th.retryWaiting) return { tone: 'open', text: 'retrying: the agent answers next' };
  if (th.commentFailed) return { tone: 'open', text: 'comment failed · retry or write again' };
  const attempt = [last && last.start, comments.length ? comments[comments.length - 1].start : null]
    .filter(Boolean).sort(bySeq).pop() || null;
  const replies = (th.replies || []).filter(function(r) { return !r.reject; });
  const lastReply = replies[replies.length - 1] || null;
  if (lastReply && (!attempt || lastReply.seq > attempt.seq)) {
    if (task && task.max_cost_usd != null && planCost(task) >= Number(task.max_cost_usd)) {
      return { tone: 'open', text: 'budget spent: raise it and the agent answers' };
    }
    return { tone: 'open', text: 'reply waiting for agent' };
  }
  return null;
}

// "working… 18s", and after a minute a hint that it takes long. { text, hint, slow }
export function workingLine(startTs, nowSecs) {
  const secs = Math.max(0, Math.floor((nowSecs || 0) - (startTs || 0)));
  const slow = secs >= 60;
  return { text: 'working… ' + (secs >= 60 ? Math.floor(secs / 60) + 'm ' + (secs % 60) + 's' : secs + 's'), secs: secs, slow: slow,
    hint: slow ? 'taking long: a cold session can be slow. You can wait, or open the session in a terminal.' : '' };
}

export function itemStateLabel(it) {
  if (it.waits_for === 'answer') return it.question ? 'asks you' : 'needs your answer';
  if (it.waits_for === 'approval') return 'needs your approval';
  return STATE_LABEL[it.state] || it.state || '';
}

// The item header: { title, role, state, label, mark, meta: '2 turns · $0.981 · session 7f3a9c21', session, command }
export function itemHeader(task, it, thread) {
  let session = '';
  thread.turns.forEach(function(t) { if (t.sid && !t.resumeFailed) session = t.sid; });
  const priced = typeof it.cost_usd === 'number' && it.cost_usd > 0, cost = priced ? it.cost_usd : 0;
  const meta = [plural(thread.turns.length, 'turn')];
  if (priced) meta.push('$' + cost.toFixed(3));
  if (session) meta.push('session ' + shortSession(session));
  const st = storyState(it);
  return {
    key: it.key, title: it.title || it.key, role: it.role || 'agent', group: it.group || '', state: st, label: itemStateLabel(it),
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

// What Resolve does on a thread root, said on its button: an approval item starts, an asked item takes the
// note as its answer and runs again (so the note is required), a legacy question just closes.
export function resolveKind(it) {
  if (it.role === 'human') return { label: 'Resolve', needNote: false, title: 'Close the question: the work after it may go on' };
  if (it.waits_for === 'approval') return { label: 'Resolve · approve', needNote: false, title: 'Approve the item: it starts and the work after it may go on (the note is optional)' };
  return { label: 'Resolve · answer', needNote: true, title: 'Answer with the note: the item runs again with it (the note is required)' };
}

// What pressing Reply & resolve or Reject on a thread root does, in words: Reply & resolve's tooltip; Reject's
// confirm line, shown before anything is written. { resolve, reject }
export function rootConsequences(task, it) {
  const next = itemsOf(task).filter(function(i) { return (i.after || []).indexOf(it.key) >= 0 && i.state !== 'done' && i.state !== 'dropped'; })
    .map(function(i) { return i.key; });
  const names = next.join(', '), one = next.length === 1;
  const then = next.length ? ' ' + names + (one ? ' no longer waits' : ' no longer wait') + ' for it.' : '';
  const held = next.length ? ' ' + names + (one ? ' stays' : ' stay') + ' waiting.' : '';
  const reported = (task.turns ? entriesOf(task) : []).some(function(e) { return e.item === it.key && e.action === 'REPORT'; });
  const resolve = it.role === 'human' ? 'Closes this question; the text in the box is kept as the conclusion.' + then
    : it.waits_for === 'approval' ? (reported ? 'Approves this result and marks the item done; the text in the box is kept as your note.' + then
      : 'Approves this item: it starts; the text in the box is kept as your note.')
    : 'Sends the text in the box as your answer: the agent runs again with it.';
  return { resolve: resolve + ' The thread closes.', reject: 'Blocks this item with the text in the box as the reason.' + held };
}

// Whether the item takes a reply here and which buttons its state allows, in the order they are
// drawn (the primary one last). { visible, reason, placeholder, buttons: [{ act, label, kind, title }] }
// act: reply | fresh | session | drop | approve | reject. 'session' copies `command`.
export function composerModel(task, it, thread) {
  if (!it) return { visible: false, reason: '', buttons: [] };
  if (task.status !== 'EXPLORING') return { visible: false, reason: 'The task is closed: it takes no replies.', buttons: [] };
  if (it.state === 'dropped') return { visible: false, reason: 'This item is dropped.', buttons: [] };
  if (DIRECTOR_ROLES[it.role]) return { visible: false, reason: "The planner's item takes no replies: message the planner from the timeline.", buttons: [] };
  const human = it.role === 'human';
  const card = human && !!(it.form && (it.form.fields || []).length);   // a form card submits and closes it (question-card.js)
  if (human && it.state === 'done') return { visible: false, reason: 'Answered.', buttons: [] };
  const ran = !!(thread && thread.turns.length);
  const command = thread ? resumeCommand(thread) : '';
  const b = [];
  if (it.state !== 'done') b.push({ act: 'drop', label: 'Drop', kind: 'ghost', title: 'Drop the item (the text is the reason)' });
  // a root waits for a person (or is a legacy question): Reply is a comment, Resolve closes it with a note
  const root = human || !!it.waits_for;
  const proposal = root && thread ? thread.proposal : '';
  const kind = resolveKind(it);
  const does = root ? rootConsequences(task, it) : null;
  // Reply & resolve sends at once (no confirm): the text is the closing note, or the agent's proposed conclusion
  // when the box is empty; it sits next to Reply, after the other buttons
  const resolveBtn = root && !card && it.state !== 'done' ? { act: 'resolve', label: 'Reply & resolve', kind: '', proposal: proposal,
    needNote: kind.needNote, title: 'Manual override: ' + does.resolve + (proposal ? " With an empty box the note is the agent's proposed conclusion." : '') } : null;
  if ((it.waits_for === 'approval' || human) && !card) b.push({ act: 'reject', label: 'Reject', kind: '', confirm: does.reject, title: 'Block the item with the text as the reason' });
  const sessionLost = root && !!(thread && thread.commentFailed && thread.commentFailed.resumeFailed);
  if ((ran && !root) || sessionLost) b.push({ act: 'fresh', label: 'Start fresh', kind: '', title: 'Reply in a new session instead of resuming the last one' });
  if (command && it.state !== 'running' && it.state !== 'ready') b.push({ act: 'session', label: 'Open session', kind: '', title: 'Copy: ' + command, command: command });
  if (resolveBtn) b.push(resolveBtn);
  b.push({ act: 'reply', label: card ? 'Comment' : 'Reply', kind: 'primary',
    title: root ? 'Send a comment: the agent answers with a comment' : it.state === 'running' ? 'Queued: runs after this turn' : ran ? 'Resume the session with this reply' : 'The first run reads it' });
  const placeholder = card ? 'Discuss with the agent before submitting…'
    : human ? 'Your answer…'
    : root ? 'Reply to the agent…'
    : it.state === 'blocked' ? 'Reply to clear the block…'
    : it.state === 'done' ? 'Follow up: the item reopens…'
    : it.state === 'running' ? 'Reply: queued until this turn ends…'
    : ran ? 'Reply: the next turn reads it…'
    : 'Add to the brief…';
  return { visible: true, reason: '', placeholder: placeholder, buttons: b, root: root, needNote: root && kind.needNote };
}

// How a turn's outcome reads in a thread.
export const OUTCOME_WORD = { done: 'report', asked: 'asked', blocked: 'blocked', running: 'working', ran: 'ended without a report' };

// The request for a composer button: { endpoint, body } for POST /api/items/<endpoint>, or null when
// the button needs text it does not have. 'session' sends nothing.
export function composerRequest(act, text, opts) {
  text = String(text || '').trim();
  opts = opts || {};
  // `open`: the item is a thread root, so a reply is a comment that leaves it waiting
  if (act === 'reply') return text ? { endpoint: 'reply', body: opts.open ? { summary: text, open: true } : { summary: text } } : null;
  if (act === 'fresh') return text ? { endpoint: 'reply', body: opts.open ? { summary: text, fresh: true, open: true } : { summary: text, fresh: true } } : null;
  if (act === 'reject') return text ? { endpoint: 'reject', body: { reason: text } } : null;
  if (act === 'drop') return { endpoint: 'drop', body: { reason: text || 'dropped from the dashboard' } };
  if (act === 'approve') return { endpoint: 'approve', body: {} };
  if (act === 'resolve') return opts.needNote && !text ? null : { endpoint: 'resolve', body: text ? { note: text } : {} };
  if (act === 'retry_comment') return { endpoint: 'retry-comment', body: {} };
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
  const marks = [];
  const mark = function(html) { marks.push(html); return '\uE000' + (marks.length - 1) + '\uE001'; };
  const src = String(text || '')
    .replace(/(`[^`\n]+`)|\[\[([^\]\n]+)\]\]|(^|[\s(])@([A-Za-z0-9_.@-]*[A-Za-z0-9_])/gm, function(m, code, ref, pre, k) {
      if (code) return m;
      if (ref) return mark('<span class="th-ref">[[' + escapeHtml(ref) + ']]</span>');
      return pre + mark(known[k] ? '<span class="th-ref">@' + escapeHtml(k) + '</span>' : '@' + escapeHtml(k));
    });
  let html = renderRich(src);
  // One plain paragraph stays inline (replies sit inside a line); anything richer keeps its blocks.
  const one = /^<div class="rich"><p>((?:(?!<\/p>).)*)<\/p><\/div>$/s.exec(html);
  if (one) html = one[1];
  return html.replace(/\uE000(\d+)\uE001/g, function(_, i) { return marks[+i]; });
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


// "48s", "2m 10s", "1h 5m"; '' for nothing
export function fmtSpan(secs) {
  const s = Math.round(secs);
  if (!(s > 0)) return '';
  if (s < 60) return s + 's';
  if (s < 3600) return Math.floor(s / 60) + 'm' + (s % 60 ? ' ' + (s % 60) + 's' : '');
  return Math.floor(s / 3600) + 'h' + (Math.floor(s / 60) % 60 ? ' ' + (Math.floor(s / 60) % 60) + 'm' : '');
}
const fmtCost = function(c) { return '$' + (c >= 10 ? c.toFixed(1) : c.toFixed(2)); };
const runSecs = function(runs) {
  let s = 0;
  runs.forEach(function(r) { if (r && r.finished_at && r.started_at) s += r.finished_at - r.started_at; });
  return s;
};
const ROW_SKIP = { goal: 1, summary: 1, refs: 1 };

// A done item's filled output fields for the right timeline: short values as chips, long ones as
// expandable entries ({ k, html }). Creator-locked inputs and built-ins are left out.
export function rowFormParts(it) {
  const f = it.form;
  if (!f) return { chips: [], longs: [] };
  const vals = f.values || {}, locked = {};
  (f.fields || []).forEach(function(x) { if (x.locked !== undefined ? x.locked : x.fill === 'creator') locked[x.name] = 1; });
  const chips = [], longs = [];
  Object.keys(vals).forEach(function(k) {
    const v = vals[k];
    if (ROW_SKIP[k] || locked[k] || v === undefined || v === null || v === '' || (Array.isArray(v) && !v.length)) return;
    const s = formShowVal(v);
    if (s.length <= 40 && s.indexOf('\n') < 0) chips.push({ k: k, v: s, tone: formTone(k, s) });
    else longs.push({ k: k, html: renderRich(s) });
  });
  return { chips: chips, longs: longs };
}

// The one-line summary over the timeline: "6/6 done · $5.62 · 14m"; '' with no work items.
export function timelineSummary(task) {
  const its = itemsOf(task).filter(function(it) { return !DIRECTOR_ROLES[it.role] && it.state !== 'dropped'; });
  if (!its.length) return '';
  const done = its.filter(function(it) { return it.state === 'done'; }).length;
  const cost = planCost(task);  // every run, planner and director included: the task header's figure
  const secs = runSecs((task && task.runs) || []);
  const parts = [done + '/' + its.length + ' done'];
  if (cost > 0) parts.push(fmtCost(cost));
  if (fmtSpan(secs)) parts.push(fmtSpan(secs));
  return parts.join(' · ');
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
  const firstRun = {};   // an item shows when its first run started, like its block in the story
  ((task && task.runs) || []).forEach(function(r) {
    if (r && r.item && r.started_at && (!firstRun[r.item] || r.started_at < firstRun[r.item])) firstRun[r.item] = r.started_at;
  });
  const title = function(k) { const i = itemByKey(task, k); return i ? i.title || k : k; };
  const rows = its.filter(function(it) { return it.state !== 'dropped' || it.key === openKey; }).map(function(it) {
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
      : firstRun[it.key] ? fmtClock(firstRun[it.key]) : lastTs[it.key] ? fmtClock(lastTs[it.key]) : '';
    const myRuns = ((task && task.runs) || []).filter(function(r) { return r && r.item === it.key; });
    const parts = st === 'done' && it.role !== 'human' ? rowFormParts(it) : { chips: [], longs: [] };
    const owes = st !== 'done' && st !== 'dropped' && it.role !== 'human' && it.form
      ? (it.form.fields || []).filter(function(x) {
        return !ROW_SKIP[x.name] && x.fill !== 'creator' && x.fill !== 'person' && !(x.locked !== undefined && x.locked) &&
          ((it.form.values || {})[x.name] === undefined || (it.form.values || {})[x.name] === '');
      }).map(function(x) { return x.name; }) : [];
    const facts = [];
    const dur = fmtSpan(runSecs(myRuns));
    if (dur) facts.push({ k: 'dur', v: dur });
    if (typeof it.cost_usd === 'number' && it.cost_usd > 0) facts.push({ k: 'cost', v: fmtCost(it.cost_usd) });
    const lastRun = myRuns[myRuns.length - 1];
    const mdl = lastRun ? runModelName(lastRun).replace(/-\d.*$/, '') : '';
    if (mdl) facts.push({ k: 'model', v: mdl });
    if (myRuns.length > 1) facts.push({ k: 'turns', v: myRuns.length + ' turns' });
    if (c.discussionCount > 0) facts.push({ k: 'replies', v: plural(c.discussionCount, 'reply') });
    if (it.state === 'waiting') {
      const left = (it.after || []).filter(function(k) { const d = itemByKey(task, k); return !d || d.state !== 'done'; });
      if (left.length) facts.push({ k: 'after', v: 'after ' + left.join(', ') });
    }
    return {
      // a question is the agent's to the person: no 'human' role pill
      kind: 'item', key: it.key, title: it.title || it.key, role: it.role === 'human' ? '' : it.role || 'agent', st: st, meta: meta,
      preview: preview.replace(/`/g, ''), tone: tone, count: c.count, open: it.key === openKey,
      question: it.role === 'human',  // its marker is the question badge: ? while open, ✓ once resolved
      group: it.group || '', accept: st === 'done' || st === 'blocked' ? '' : acceptLine(it), parent: it.parent || '',
      chips: parts.chips, longs: parts.longs, owes: owes, facts: facts,
    };
  });
  return nestRows(groupRows(rows));
}

// Put each item right after its parent container (work-item-forms.md §3.1) and give the rows `depth` (0 at the
// top) and `kids` (how many items a container holds, in all). A row whose parent is not shown keeps its place.
export function nestRows(rows) {
  const shown = {};
  rows.forEach(function(r) { if (r.kind === 'item') shown[r.key] = r; });
  const kids = {};
  rows.forEach(function(r) {
    if (r.kind === 'item' && r.parent && shown[r.parent] && r.parent !== r.key) (kids[r.parent] = kids[r.parent] || []).push(r);
  });
  const out = [], seen = {};
  const put = function(r, depth) {
    if (seen[r.key]) return;
    seen[r.key] = true;
    const sub = kids[r.key] || [];
    out.push(Object.assign(r, { depth: depth, kids: 0 }));
    const at = out.length - 1;
    sub.forEach(function(c) { put(c, depth + 1); });
    out[at].kids = out.length - at - 1;
  };
  rows.forEach(function(r) {
    if (r.kind !== 'item') { out.push(r); return; }
    if (r.parent && shown[r.parent] && r.parent !== r.key) return;   // placed under its parent
    put(r, 0);
  });
  rows.forEach(function(r) { if (r.kind === 'item' && !seen[r.key]) put(r, 0); });   // a parent cycle: nothing is lost
  return out;
}

// The first non-empty line of an item's payload (its target or prompt; the string itself): the acceptance line.
export function acceptLine(it) {
  const p = it.payload;
  const text = typeof p === 'string' ? p : p && typeof p === 'object' ? p.target || p.prompt || '' : '';
  const line = String(text).split('\n').map(function(l) { return l.trim(); }).filter(Boolean)[0] || '';
  return line.replace(/`/g, '');
}

// Cluster work items of one group next to its first member and put a header row before each cluster:
// { kind: 'group', key, name, count }. Ungrouped and plan rows keep their place.
export function groupRows(rows) {
  const members = {};
  rows.forEach(function(r) { if (r.kind === 'item' && r.group) (members[r.group] = members[r.group] || []).push(r); });
  const out = [], done = {};
  rows.forEach(function(r) {
    if (r.kind !== 'item' || !r.group) { out.push(r); return; }
    if (done[r.group]) return;
    done[r.group] = true;
    const m = members[r.group];
    out.push({ kind: 'group', key: 'group:' + r.group, name: r.group, count: m.length });
    m.forEach(function(x) { out.push(x); });
  });
  return out;
}

// Files the thread produced or cites: each turn's report refs, the item's diff, the refs its
// replies quote or name. [{ path, from, diff }]
export function threadArtifacts(it, thread) {
  const out = [], seen = {};
  const add = function(path, from, diff) {
    if (!path || seen[path]) return;
    seen[path] = 1;
    out.push({ path: path, from: from, diff: !!diff, item: it.key, itemTitle: it.title || it.key,
      kind: /\.log$/.test(path) ? 'log' : /handoff/.test(path) || /\.md$/.test(path) ? 'doc' : 'file' });
  };
  thread.turns.slice().reverse().forEach(function(t) {
    [t.report, t.blocked, t.ask].forEach(function(e) {
      if (e) entryFiles(e).forEach(function(f) { if (!f.modified) add(f.path, 'turn ' + t.n); });
    });
  });
  const g = it.git;
  if (g && g.diff_ref && ((g.files || []).length || g.added || g.deleted)) add(g.diff_ref, '+' + (g.added || 0) + ' −' + (g.deleted || 0), true);
  thread.replies.forEach(function(r) {
    r.parts.forEach(function(p) { if (p.kind === 'quote' && p.src) add(p.src.split(' · ')[0], 'quoted'); });
    r.refs.forEach(function(ref) { if (typeof ref === 'string' && ref[0] !== '@') add(ref, 'cited'); });
  });
  return out;
}

// The one line a folded turn shows: its outcome's headline.
export function turnHeadline(t) {
  const e = t.report || t.blocked || t.ask;
  const raw = e ? (e.action === 'ASK' ? e.question || e.summary : e.reason || e.summary) : t.failure ? t.failure.subtype : '';
  return splitSummary(String(raw || '').trim()).head;
}

// ---- Route ----------------------------------------------------------------------------------------

// `#<task>/<item>` opens an item's thread view; `#<task>` names a task. { task, item } or null.
export function parseItemRoute(hash) {
  const h = String(hash || '').replace(/^#/, '').split('?')[0];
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

// `#<task>?view=audit&tab=files`: the page and right-panel tab ride after a `?`; the Changes tab adds its source
// (`diff=<item>`, absent for the task total) and focused file (`file=<path>`). { view, tab, diff, file } ('' when absent).
export function parseRouteView(hash) {
  const q = String(hash || '').split('?')[1] || '';
  const p = new URLSearchParams(q);
  return { view: p.get('view') || '', tab: p.get('tab') || '', diff: p.get('diff') || '', file: p.get('file') || '' };
}

// diff: { source, path } of the Changes tab (written only when tab is 'changes')
export function routeQuery(view, tab, diff) {
  const p = [];
  if (view && view !== 'THREAD') p.push('view=' + encodeURIComponent(view.toLowerCase()));
  if (tab && tab !== 'timeline') p.push('tab=' + encodeURIComponent(tab));
  if (tab === 'changes' && diff && diff.source) p.push('diff=' + encodeURIComponent(diff.source));
  if (tab === 'changes' && diff && diff.path) p.push('file=' + encodeURIComponent(diff.path));
  return p.length ? '?' + p.join('&') : '';
}
