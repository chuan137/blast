// An item's thread (docs/design/item-threads.md): its brief, each agent turn, each person's reply,
// in board order, and what the thread view and its composer offer. Pure functions of the data the
// server sends: the item's state comes from the server (items_view); the rest is read off the
// records that carry the item key.

import { itemHeadline, itemIO } from './item-io.js';
import { entriesOf, eventsOf, itemsOf, itemByKey, entryFiles, storyState, displayItemState, runModelName, itemActions, planCost,
  isDirectorItem, itemNextTargets, isHaltedItem, detourParents, logicalItemOrder, personDrop,
  branchRoot, questionDirector, decisionBranch, descendantsOf, reviewSteps } from './board.js';
import { escapeHtml, splitSummary, cleanLead, renderRich, summaryText, summaryTitle, refsOfType } from './text.js';
import { fmtClock, plural } from './format.js';
import { formShowVal, fieldRows, reportFieldRows, isSummarized, resultRows, rowTone } from './fields.js';
import { LEGACY_RESULT_FIELD, withLegacy } from './legacy-fields.js';
import { hasCard } from './cards.js';
import { directorOf } from './fleet.js';
export { formShowVal, formTone } from './fields.js';

// Roles whose items direct the task: they take no replies (core refuses them).

// What a person writes on an item; never part of an agent's turn.
const PERSON_ACTIONS = { HUMAN_REPLY: 1, RETRY: 1, DROP: 1 };

const bySeq = (a, b) => (a.seq || 0) - (b.seq || 0);

export function shortSession(sid) { return sid ? String(sid).slice(0, 8) : ''; }

// The records that carry the item key, in board order: its ITEM, runs (AGENT_STARTED and their
// AGENT_FINISHED), REPORT / BLOCKED / notes, replies, RETRY, and a DROP naming it.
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

// The HUMAN_REPLY a reply turn answers (work.reply), or null.
export function replyOfStart(start) {
  const w = (start && start.work) || {};
  return w.reply || null;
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

// A provider can return an error message in a successfully delivered result envelope.
function runFailure(finish) {
  const data = finish.data || {};
  const reason = typeof data.result === 'string' ? data.result.trim() : '';
  return { outcome: finish.outcome || 'error', subtype: data.subtype === 'success' ? '' : data.subtype || '',
    ...(reason ? { reason } : {}) };
}

// A comment turn as a thread block: running, a comment (ok), or failed (outcome, subtype). The comment is the
// agent's REPLY record.
function commentModel(start, finish, n, reply) {
  const data = (finish && finish.data) || {};
  const ok = !!reply;
  const x = reply ? { body: summaryText(reply.summary), resolution: String(reply.resolution || '').trim() }
    : { body: '', resolution: '' };
  const failed = !!finish && !ok;
  return {
    n: n, id: start.id, start: start, finish: finish, reply: replyOfStart(start), written: reply || null,
    author: start.role || start.author || 'agent', ts: reply ? reply.timestamp || 0 : finish && finish.timestamp ? finish.timestamp : start.timestamp || 0,
    startTs: start.timestamp || 0, running: !finish && !reply, ok: ok, text: x.body, resolution: x.resolution,
    failure: failed ? (finish.outcome === 'ok' ? { outcome: 'empty', subtype: '', reason: 'the agent gave no comment' }
      : runFailure(finish)) : null,
    resumeFailed: failed && data.subtype === 'resume_failed',
    cost: finish && typeof finish.cost_usd === 'number' ? finish.cost_usd : null, sid: (finish && finish.session_id) || start.session_id || '',
  };
}

// The BLOCKED the harness (author `blast`) writes once automatic restarts ran out; its title is the
// run's error (admit.failed_item_reason), so it is matched by author, not by title.
export function isRestartsExhausted(e) {
  return e.action === 'BLOCKED' && e.author === 'blast';
}

function lastAction(list, action) {
  for (let i = list.length - 1; i >= 0; i--) if (list[i].action === action) return list[i];
  return null;
}

function turnModel(start, finish, records, n, afterYield) {
  const data = (finish && finish.data) || {};
  const report = lastAction(records, 'REPORT'), blocked = lastAction(records, 'BLOCKED'), yieldRec = lastAction(records, 'YIELD');
  const failure = finish && finish.outcome && finish.outcome !== 'ok'
    ? runFailure(finish) : null;
  const reply = replyOfStart(start);
  const outcome = !finish ? 'running' : report ? 'done' : yieldRec ? 'yielded' : blocked ? 'blocked' : failure ? failure.outcome : 'ran';
  return {
    n: n, id: start.id, start: start, finish: finish, records: records,
    sid: (finish && finish.session_id) || start.session_id || '', resumed: !!start.resumed, cwd: start.cwd || '',
    reply: reply, kind: reply ? 'reply' : afterYield ? 'resume' : n === 1 ? 'first' : 'restart',
    afterYield: afterYield || null, yieldRec: yieldRec,
    role: start.role || '', author: start.author || start.role || 'agent',
    model: runModelName({ models: data.models, model: start.model }),
    ts: start.timestamp || 0, secs: finish && finish.timestamp && start.timestamp ? Math.round(finish.timestamp - start.timestamp) : null,
    cost: finish && typeof finish.cost_usd === 'number' ? finish.cost_usd : null,
    report: report, blocked: blocked, failure: failure, git: data.git || null,
    resumeFailed: !!(failure && failure.subtype === 'resume_failed'),
    notes: records.filter(function(r) { return r !== report && r !== blocked && r !== yieldRec; }),
    outcome: outcome,
  };
}

// The thread, grouped: { brief, turns, replies, blocks } where blocks are in board order:
//   { kind: 'session', turn, label }      before a turn after the first that did not just resume the same session
//   { kind: 'turn', turn, folded }        one run; all but the latest fold to one line
//   { kind: 'reply', e, parts, pending, queued }
//   { kind: 'exhausted', e }              restarts ran out (the harness BLOCKED)
//   { kind: 'record', e }                 a REPORT / BLOCKED / note written outside a run
//   { kind: 'event', e, label }           RETRY, DROP
//   { kind: 'comment', c }                a comment turn (running, ok = the agent's comment, or failed); not a turn
// A record written while a run is open belongs to that turn, except what a person writes: a reply
// written during a run is its own block after the turn (it is queued).
// Only transitions that actually reopen this child can date its card.
function latestOpening(entries, key) {
  return entries.filter(e =>
    (e.action === 'DELEGATE' && e.item === key && e.delegated_for) ||
    (e.action === 'FLOW_LOOP' && e.changes?.[key]?.staged === null)
  ).pop();
}

export function itemThread(task, key) {
  const recs = itemRecords(task, key);
  const human = (itemByKey(task, key) || {}).role === 'human';
  const brief = recs.find(function(r) { return r.action === 'ITEM'; }) || null;
  const finishes = {};
  recs.forEach(function(r) { if (r.action === 'AGENT_FINISHED' && typeof r.started === 'string' && !finishes[r.started]) finishes[r.started] = r; });
  const starts = recs.filter(function(r) { return r.action === 'AGENT_STARTED'; });
  const written = {};
  recs.forEach(function(r) { if (isAgentReply(r) && typeof r.started === 'string' && !written[r.started]) written[r.started] = r; });
  const comments = starts.filter(isCommentStart).map(function(s, i) { return commentModel(s, finishes[s.id] || null, i + 1, written[s.id]); });
  const runs = starts.filter(function(s) { return !isCommentStart(s); })
    .map(function(s) { return { start: s, finish: finishes[s.id] || null, records: [] }; });
  const loose = [];
  recs.forEach(function(r) {
    if (r.action === 'ITEM' || r.action === 'AGENT_STARTED' || r.action === 'AGENT_FINISHED' || isAgentReply(r)) return;
    if (r.action !== 'STALE_REPORT' && !PERSON_ACTIONS[r.action] && !isRestartsExhausted(r)) {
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

  // earlier settled turns stay open while the latest one runs, and fold to one line once it settles
  const lastSettled = !!(lastTurn && (lastTurn.finish || lastTurn.report || lastTurn.blocked));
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
    blocks.push({ kind: 'turn', seq: t.start.seq, turn: t, folded: i < turns.length - 1 && lastSettled });
  });
  const replies = [];
  loose.forEach(function(e) {
    if (e.action === 'HUMAN_REPLY') {
      const accepting = !e.reject;
      const pending = accepting && (!lastAttempt || e.seq > lastAttempt.start.seq);
      const queued = pending && !!lastAttempt && (!lastAttempt.finish || lastAttempt.finish.seq > e.seq);
      const said = summaryText(e.summary);
      const b = { kind: 'reply', seq: e.seq, e: e, text: said, parts: parseReply(said),
        fresh: !!e.fresh, refs: e.refs || [], reject: !!e.reject, pending: pending, queued: queued };
      replies.push(b);
      blocks.push(b);
    } else if (e.action === 'STALE_REPORT') {
      blocks.push({ kind: 'event', seq: e.seq, e, label: 'Superseded review · ' + e.id, text: summaryText(e.summary) });
    } else if (isRestartsExhausted(e)) {
      blocks.push({ kind: 'exhausted', seq: e.seq, e: e });
    } else if (PERSON_ACTIONS[e.action]) {
      const who = e.author || 'a person';
      // a RETRY right after a comment turn retries that turn (the item itself is not blocked)
      const before = starts.filter(function(x) { return x.seq < e.seq; }).pop();
      const commentRetry = human || (before && isCommentStart(before));
      const label = e.action === 'RETRY' ? who + (commentRetry ? " retried the agent's answer" : ' retried the item')
        : e.action === 'DROP' ? who + ' dropped the item' : who + ' ' + String(e.action).toLowerCase();
      blocks.push({ kind: 'event', seq: e.seq, e: e, label: label, text: String(e.prompt || summaryText(e.summary)).trim() });
    } else if (e.action !== 'YIELD' && e.action !== 'DELEGATE') {   // YIELD is shown via its child items
      blocks.push({ kind: 'record', seq: e.seq, e: e });
    }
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
  // The card (what the item itself produced) and the discussion (what people and the agent said).
  // The primary turn is the latest run: its outcome is the Deliverable, so a rework turn's headline and form
  // values always bind together. Earlier runs that failed (no report or block) are its prior attempts; earlier
  // yielding runs show through their child items; earlier settled runs are messages of the discussion.
  const personReplies = replies.filter(function(r) { return !r.e.agent; });
  // a question closed by one plain (not open) reply (`blast bb report`): that is the card's answer, not a comment
  const plainAnswer = human ? personReplies.filter(function(r) { return !r.e.open && !r.reject; }).pop() || null : null;
  const firstReply = personReplies.filter(function(r) { return r !== plainAnswer; })[0] || null;
  const primaryTurn = lastTurn;
  const earlier = turns.slice(0, -1);
  const settledTurn = function(t) { return !!(t.report || t.blocked); };
  const priorAttempts = earlier.filter(function(t) { return !t.yieldRec && !settledTurn(t); });
  const yieldTurns = earlier.filter(function(t) { return !!t.yieldRec && !settledTurn(t); });
  const inCard = {};
  priorAttempts.concat(yieldTurns).forEach(function(t) { inCard[t.n] = 1; });
  if (primaryTurn) inCard[primaryTurn.n] = 1;
  // a human item's report written outside a run (the form's Submit) is its output too
  const reportRec = human ? blocks.filter(function(b) { return b.kind === 'record' && b.e.action === 'REPORT'; }).pop()
    || null : !primaryTurn ? blocks.filter(function(b) { return b.kind === 'record' && b.e.action === 'REPORT' && (!firstReply || b.seq < firstReply.seq); }).pop() || null : null;
  // a REPORT / BLOCKED written outside a run before any person's reply is the item's own result, not a message
  const ownRecord = function(b) {
    return b.kind === 'record' && (b.e.action === 'REPORT' || b.e.action === 'BLOCKED') && (!firstReply || b.seq < firstReply.seq);
  };
  const discussionBlocks = blocks.filter(function(b) {
    if (b === plainAnswer || b === reportRec || ownRecord(b)) return false;
    if (b.kind === 'turn') return !inCard[b.turn.n];
    if (b.kind === 'session') return !inCard[b.turn.n];
    return true;
  });
  // Direct child work items (yielded under this item) appear in the subthread stream as standalone item cards,
  // interleaved chronologically alongside human replies and agent comments.
  const allEntries = entriesOf(task), allEvents = eventsOf(task);
  const childItems = itemsOf(task).filter(function(c) {
    return !!c && c.parent === key && c.key !== key && inThreadItem(task, c);
  });
  childItems.forEach(function(c) {
    const rec = allEntries.find(function(e) { return e.action === 'ITEM' && e.key === c.key; });
    const startEv = !rec ? allEvents.find(function(e) { return e.action === 'AGENT_STARTED' && e.item === c.key; }) : null;
    // a delegate reruns under one key: its card sits at the latest round that (re)opened it
    const round = latestOpening(allEntries, c.key);
    const seq = round && typeof round.seq === 'number' ? round.seq
      : rec && typeof rec.seq === 'number' ? rec.seq
      : startEv && typeof startEv.seq === 'number' ? startEv.seq : Number.MAX_SAFE_INTEGER;
    const ts = (round && round.timestamp) || (rec && rec.timestamp) || (startEv && startEv.timestamp) || c.added_at || 0;
    discussionBlocks.push({ kind: 'child', seq: seq, ts: ts, item: c });
  });
  if (childItems.length) {
    discussionBlocks.forEach(function(b, i) { b._di = i; });
    discussionBlocks.sort(function(a, b) { return ((a.seq || 0) - (b.seq || 0)) || (a._di - b._di); });
  }
  const item = itemByKey(task, key);
  const outputSeq = primaryTurn
    ? (primaryTurn.finish && typeof primaryTurn.finish.seq === 'number' ? primaryTurn.finish.seq
      : primaryTurn.report && typeof primaryTurn.report.seq === 'number' ? primaryTurn.report.seq
      : primaryTurn.blocked && typeof primaryTurn.blocked.seq === 'number' ? primaryTurn.blocked.seq
      : primaryTurn.start.seq)
    : plainAnswer && typeof plainAnswer.seq === 'number' ? plainAnswer.seq
    : reportRec && typeof reportRec.seq === 'number' ? reportRec.seq
    : Number.MAX_SAFE_INTEGER;
  const hasTurnReply = !!(primaryTurn && (primaryTurn.report || primaryTurn.blocked));
  const hasOwnOutput = hasTurnReply || !!plainAnswer || !!reportRec || !!(item && (item.state === 'done' || item.state === 'blocked'));
  const outputTs = primaryTurn
    ? ((primaryTurn.finish && primaryTurn.finish.timestamp) || (primaryTurn.report && primaryTurn.report.timestamp) || (primaryTurn.blocked && primaryTurn.blocked.timestamp) || primaryTurn.ts || 0)
    : plainAnswer ? (plainAnswer.e.timestamp || 0)
    : reportRec ? (reportRec.e.timestamp || 0)
    : 0;
  const outputAuthor = plainAnswer ? (plainAnswer.e.author || 'human')
    : reportRec ? (reportRec.e.author || (human ? 'human' : (item && item.role) || 'agent'))
    : primaryTurn ? (primaryTurn.role || primaryTurn.author || (item && item.role) || 'agent')
    : (human ? 'human' : (item && item.role) || 'agent');
  const card = { primaryTurn: primaryTurn, priorAttempts: priorAttempts, yieldTurns: yieldTurns,
    outputSeq: outputSeq, outputTs: outputTs, outputAuthor: outputAuthor, hasOwnOutput: hasOwnOutput,
    declined: !!(item && item.declined) || !!(reportRec && reportRec.e && reportRec.e.declined),
    output: primaryTurn ? { kind: 'turn', turn: primaryTurn }
      : plainAnswer ? { kind: 'reply', e: plainAnswer.e, text: plainAnswer.text, author: plainAnswer.e.author || '' }
      : reportRec ? { kind: 'report', e: reportRec.e, text: summaryText(reportRec.e.summary), author: reportRec.e.author || '', declined: !!reportRec.e.declined }
      : null };
  const discussionCount = discussionBlocks.filter(function(b) { return b.kind !== 'child' && isMessageBlock(b); }).length;
  // Gmail's count: every message of the thread, the item's own settled output included — but a thread with
  // nothing besides that output is no conversation (single-pass: 0, no divider). A role-less thread root has no
  // output of its own; a running or open output is no message yet.
  const otherMsg = discussionBlocks.filter(isMessageBlock).length;
  const settledState = !!(item && (item.state === 'done' || item.state === 'blocked'));
  const settledOut = Boolean(item && item.role) && (hasTurnReply || !!plainAnswer || !!reportRec
    || (settledState && !(primaryTurn && !hasTurnReply)));
  const outputInThread = otherMsg === 0 ? false : settledOut;
  const messageCount = otherMsg === 0 ? 0 : otherMsg + (outputInThread ? 1 : 0);
  const commentRunning = lastComment && lastComment.running ? lastComment : null;
  const commentFailed = lastComment && lastComment.failure && !retried ? lastComment : null;
  const retryWaiting = retried && !!(lastComment && lastComment.failure);
  const lastCommentStartSeq = lastComment && lastComment.start ? (lastComment.start.seq || 0) : 0;
  const openComments = personReplies.filter(function(r) { return r.e.open && !r.reject; });
  const lastOpenComment = openComments[openComments.length - 1] || null;
  const pendingComment = !!(lastOpenComment && (lastOpenComment.seq || 0) > lastCommentStartSeq);
  return { key: key, brief: brief, turns: turns, replies: replies, blocks: blocks, comments: comments,
    card: card, discussionBlocks: discussionBlocks, hasOwnOutput: hasOwnOutput, messageCount: messageCount,
    otherMsg: otherMsg, outputInThread: outputInThread, childCount: childItems.length, discussionCount: discussionCount,
    // the comment turn in flight, the failed one that is the latest attempt, the conclusion the last agent comment proposes
    commentRunning: commentRunning,
    commentFailed: commentFailed,
    retryWaiting: retryWaiting,
    pendingComment: pendingComment,
    commentInFlight: !!(commentRunning || retryWaiting || pendingComment),
    proposal: okComments.length ? okComments[okComments.length - 1].resolution : '' };
}

function inThreadItem(task, c) {
  if (c.state !== 'dropped') return true;
  const ran = ((task && task.runs) || []).some(function(r) { return r && r.item === c.key; })
    || eventsOf(task).some(function(e) { return e.action === 'AGENT_STARTED' && e.item === c.key; });
  const blk = entriesOf(task).some(function(e) { return e.item === c.key && e.action === 'BLOCKED'; });
  return ran || blk || !!personDrop(task, c.key);   // a question a person dropped stays
}

const END = Number.MAX_SAFE_INTEGER;

// The whole branch under `root` flattened into sibling cards in board order (work-item-ui-unification.md §4):
// { root, items, cards, messageCount }. Each card is { id, kind, seq, ts, itemKey, item, counted } plus:
//   turn      turn, priors (the failed attempts before it), latest (the item's last run)
//   reply     r (the itemThread reply block)       comment  c
//   question  thread (the human item's itemThread), discussed
//   record    e       event  b       exhausted  e       status (a step with nothing to show yet)
//   routing   e (director decision projected here, never a new child item)
// A yield turn without a report has no card: the items it yielded are its content. A director includes
// its questions but no dispatched work. `threads` caches itemThread results across calls.
export function branchThread(task, root, threads) {
  const cache = threads || {};
  const threadOf = function(k) { return cache[k] || (cache[k] = itemThread(task, k)); };
  const rootItem = itemByKey(task, root);
  const director = !!rootItem && isDirectorItem(rootItem, task);
  const under = director ? itemsOf(task).filter(it => questionDirector(task, it) === rootItem && inThreadItem(task, it))
    : descendantsOf(task, root).filter(function(d) {
    // a director below the root keeps its own children
    for (let p = itemByKey(task, d.parent), n = 0; p && p.key !== root && n < 50; p = itemByKey(task, p.parent), n++) {
      if (isDirectorItem(p, task)) return false;
    }
    return d.key !== root && inThreadItem(task, d);
  });
  const items = (rootItem ? [rootItem] : []).concat(under);
  const cards = [], staged = [];
  items.forEach(function(item) {
    const key = item.key, own = key === root, th = threadOf(key), human = item.role === 'human';
    const mine = [];
    const add = function(card) {
      const c = Object.assign({ itemKey: key, item: item, rank: 0, counted: false }, card);
      mine.push(c);
      return c;
    };
    let blocks = human ? th.discussionBlocks : th.blocks;
    if (!human && !item.role) {   // a role-less root has no output of its own: its close note is no message
      const first = th.replies.filter(function(r) { return !r.e.agent; })[0];
      blocks = blocks.filter(function(b) {
        return !(b.kind === 'record' && (b.e.action === 'REPORT' || b.e.action === 'BLOCKED') && (!first || b.seq < first.seq));
      });
    }
    let failed = [];
    const last = th.turns[th.turns.length - 1] || null;
    const turnCard = function(t, priors) {
      const running = !t.finish && !t.report && !t.blocked;
      const end = t.report || t.blocked || t.finish;
      add({ id: key + ':' + t.n, kind: 'turn', turn: t, priors: priors, latest: t === last,
        seq: running ? END : end && typeof end.seq === 'number' ? end.seq : t.start.seq,
        ts: (end && end.timestamp) || t.ts, counted: !!(t.report || t.blocked) });
    };
    th.turns.forEach(function(t) {
      const settled = !!(t.report || t.blocked), running = !settled && !t.finish && t === last;
      if (t.yieldRec && !settled && !running) return;
      if (settled || running) { turnCard(t, failed); failed = []; }
      else failed.push(t);
    });
    if (failed.length) turnCard(failed[failed.length - 1], failed.slice(0, -1));
    blocks.forEach(function(b) {
      if (b.kind === 'reply') {
        add({ id: key + ':' + b.e.id, kind: 'reply', r: b, seq: b.seq, ts: b.e.timestamp || 0, counted: true });
      } else if (b.kind === 'comment') {
        add({ id: key + ':' + b.c.id, kind: 'comment', c: b.c, seq: b.seq, ts: b.c.ts, counted: !b.c.running && !b.c.failure });
      } else if (b.kind === 'record') {
        add({ id: key + ':' + b.e.id, kind: 'record', e: b.e, seq: b.seq, ts: b.e.timestamp || 0, counted: true });
      } else if (b.kind === 'exhausted') {
        add({ id: key + ':' + b.e.id, kind: 'exhausted', e: b.e, seq: b.seq, ts: b.e.timestamp || 0 });
      } else if (b.kind === 'event') {
        if (human && b.e.action === 'DROP') return;   // the question card says it
        add({ id: key + ':' + b.e.id, kind: 'event', b: b, seq: b.seq, ts: b.e.timestamp || 0 });
      }
    });
    // a reply queued on a run stays below that run's card
    const lastRunSeq = mine.reduce(function(m, c) { return c.kind === 'turn' ? Math.max(m, c.seq) : m; }, 0);
    mine.forEach(function(c) {
      if (c.kind === 'reply' && c.r.queued && lastRunSeq) { c.seq = Math.max(c.seq, lastRunSeq); c.rank = 2; }
    });
    if (human) {
      const open = item.state !== 'done' && item.state !== 'dropped';
      // the root's own question shows once there is something on it; a yielded one is always its card
      if (!own || th.hasOwnOutput || (open && hasCard(item))) {
        const rec = entriesOf(task).find(function(e) { return e.action === 'ITEM' && e.key === key; });
        const round = latestOpening(entriesOf(task), key);
        const at = round || rec;
        const said = mine.filter(function(c) { return c.kind === 'reply' || c.kind === 'comment'; });
        let seq = at && typeof at.seq === 'number' ? at.seq : END, rank = 0;
        if (own) { seq = open ? END : th.card.outputSeq; rank = 1; }
        else if (open && said.length) { seq = said.reduce(function(m, c) { return Math.max(m, c.seq); }, seq); rank = 3; }
        add({ id: key + ':' + ((rec && rec.id) || 'ask'), kind: 'question', thread: th, discussed: said.length > 0,
          seq: seq, rank: rank, ts: (own && th.card.outputTs) || (at && at.timestamp) || item.added_at || 0,
          counted: !own || !!th.hasOwnOutput });
      }
    } else if (!own && !mine.length) {
      const rec = entriesOf(task).find(function(e) { return e.action === 'ITEM' && e.key === key; });
      const opened = latestOpening(entriesOf(task), key) || rec;
      add({ id: key + ':status', kind: 'status', seq: opened?.seq ?? END,
        ts: opened?.timestamp || item.added_at || 0 });
    }
    // A staged placeholder describes future work. Its ITEM date only says when the plan was filed.
    if (item.state === 'staged' && mine.length === 1 && mine[0].kind === 'status') staged.push(mine[0]);
    else cards.push.apply(cards, mine);
  });
  if (!director && rootItem) {
    // Keep the director's own discussion and attempts in its thread. Project one decision per wake.
    const routes = itemsOf(task).filter(it => isDirectorItem(it, task) && it.transfer?.scopes?.includes(root));
    if (routes.length) {
      const reports = new Map(entriesOf(task).filter(e => e.action === 'REPORT').map(e => [e.item, e]));
      for (const item of routes) {
        const e = reports.get(item.key);
        if (!e || items.some(it => it.key === item.key)) continue;
        cards.push({ id: item.key + ':routing', itemKey: item.key, item, kind: 'routing', e,
          full: decisionBranch(task, item, e) === root,
          seq: e.seq ?? END, ts: e.timestamp || 0, rank: 0, counted: true });
      }
    }
  }
  cards.forEach(function(c, i) { c.order = i; });
  cards.sort(function(a, b) { return (a.seq - b.seq) || (a.rank - b.rank) || (a.order - b.order); });
  // Only the uninterrupted first set of steps follows the plan. A later turn
  // must never swap places with a placeholder across a question or reply.
  const steps = reviewSteps(task, rootItem);
  if (steps.length) {
    const order = new Map(steps.map((step, i) => [step.key, i]));
    const initial = [];
    for (const card of cards) {
      if (!order.has(card.itemKey) || !['turn', 'record', 'status'].includes(card.kind)
          || card.turn?.n > 1 || initial.some(c => c.itemKey === card.itemKey)) break;
      initial.push(card);
      if (card.itemKey === rootItem.review.reviewer && card.counted) break;
    }
    initial.sort((a, b) => order.get(a.itemKey) - order.get(b.itemKey));
    cards.splice(0, initial.length, ...initial);
    staged.sort((a, b) => (order.get(a.itemKey) ?? Infinity) - (order.get(b.itemKey) ?? Infinity));
  }
  cards.push(...staged);
  const counted = cards.filter(function(c) { return c.counted; });
  // nothing besides the root's own latest output is no conversation (single-pass: 0)
  const only = counted.length === 1 ? counted[0] : null;
  const rootThread = rootItem ? threadOf(root) : null;
  const single = !!only && only.itemKey === root && (only.kind === 'turn' ? only.latest
    : only.kind === 'question' || (only.kind === 'record' && only.e === (rootThread.card.output || {}).e));
  return { root: root, items: items, cards: cards, steps, messageCount: single ? 0 : counted.length };
}

// The messages of a thread, as its blocks show them: a run's report (or block), the agent's answers, the
// people's replies and yielded child items. A comment still running or failed is no message yet.
export function isMessageBlock(b) {
  if (b.kind === 'child') return true;
  if (b.kind === 'turn') return !!(b.turn && (b.turn.report || b.turn.blocked));
  if (b.kind === 'comment') return !!b.c && !b.c.running && !b.c.failure;
  return b.kind === 'reply' || b.kind === 'record';   // a record: a report written outside a run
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
// `count`: the thread's messages (itemThread's `messageCount`, Gmail-style: the settled output counts once
// anything else is in the thread), so an item that only ran has no conversation (count 0); `outputInThread` and
// `outputAuthor` say whether, and by whom, the output is one of them.
export function threadCounts(task) {
  const out = {}, last = {}, finished = {}, finishOf = {};
  const roleOf = {}, agentReplies = {};
  entriesOf(task).forEach(function(e) { if (isAgentReply(e) && typeof e.started === 'string') agentReplies[e.started] = e; });
  itemsOf(task).forEach(function(it) { roleOf[it.key] = it.role; });
  itemsOf(task).forEach(function(it) {
    out[it.key] = { turns: 0, replies: 0, answers: 0, pending: 0, queued: 0, count: 0, discussionCount: 0,
      children: [], childRunning: '', people: [], lastTs: 0, last: null, outputInThread: false, outputAuthor: '',
      thread: roleOf[it.key] === 'human', openReplies: 0, comments: 0 };
  });
  eventsOf(task).forEach(function(e) { if (e.action === 'AGENT_FINISHED' && e.started) { finished[e.started] = 1; finishOf[e.started] = e; } });
  // every message of the conversation counts: the person's replies, the agent's answers, and the note that closes it
  entriesOf(task).filter(function(e) {
    return out[e.item] && !isAgentReply(e) && e.action === 'HUMAN_REPLY';
  })
    .concat(eventsOf(task).filter(function(e) { return e.action === 'AGENT_STARTED' && out[e.item]; }))
    .sort(bySeq).forEach(function(r) {
      const c = out[r.item];
      if (r.action === 'AGENT_STARTED' && isCommentStart(r)) {
        // a comment turn is an answer once it gave a comment; running or failed it is not one
        c.thread = true; c.queued = 0; c.pending = 0; last[r.item] = r;
        const w = agentReplies[r.id], f = finishOf[r.id];
        const res = w ? summaryText(w.summary) : '';
        if (res.trim()) {
          c.answers++; c.comments++; c.lastTs = Math.max(c.lastTs, w.timestamp || 0);
          c.last = { author: r.role || r.author || 'agent', person: false, text: firstLine(extractResolution(res).body) };
        }
        return;
      }
      if (r.action === 'AGENT_STARTED') {
        c.turns++; c.queued = 0; c.pending = 0; last[r.item] = r;
        if (c.replies) { c.answers++; c.lastTs = Math.max(c.lastTs, r.timestamp || 0); }
        return;
      }
      c.replies++;
      if (r.open && !r.reject) { c.thread = true; c.openReplies++; }
      c.lastTs = Math.max(c.lastTs, r.timestamp || 0);
      const who = r.author || 'human';
      if (c.people.indexOf(who) === -1) c.people.push(who);
      if (r.reject) return;
      c.last = { author: who, person: true, text: summaryTitle(r.summary) };
      c.pending++;
      if (last[r.item] && !finished[last[r.item].id]) c.queued++;
    });
  const threads = {};
  Object.keys(out).forEach(function(k) {
    if (last[k] && finished[last[k].id]) out[k].queued = 0;  // that run ended: nothing waits on it any more
    const c = out[k];
    // the count is the thread's own: discussion messages plus yielded child items (itemThread is the single source)
    const th = threads[k] || (threads[k] = itemThread(task, k));
    c.count = th.messageCount;
    c.outputInThread = th.outputInThread;
    c.outputAuthor = th.card.outputAuthor;
    c.discussionCount = th.discussionCount;
    c.children = th.discussionBlocks.filter(function(b) { return b.kind === 'child'; }).map(function(b) { return b.item; });
    th.discussionBlocks.forEach(function(b) { if (b.kind === 'child' && b.ts) c.lastTs = Math.max(c.lastTs, b.ts); });
    if (branchRoot(task, k) !== k) return;
    // a top-level thread is the whole branch: one message per counted card
    const br = branchThread(task, k, threads);
    c.count = br.messageCount;
    c.outputInThread = br.messageCount > 0 && br.cards.some(function(x) {
      return x.counted && x.itemKey === k && (x.kind === 'turn' || x.kind === 'question' || x.kind === 'record');
    });
    c.children = [];
    br.cards.forEach(function(x) {
      if (!x.counted) return;
      c.lastTs = Math.max(c.lastTs, x.ts || 0);
      if (x.kind === 'reply') {
        const who = x.r.e.author || 'human';
        if (c.people.indexOf(who) === -1) c.people.push(who);
      } else if (x.kind !== 'routing' && x.itemKey !== k && c.children.indexOf(x.item) === -1) c.children.push(x.item);
    });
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
  if (it.role === 'human' && it.state === 'done') return { tone: 'done', text: 'Resolved' };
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
    key: it.key, title: itemHeadline(it), role: it.role || 'agent', group: it.group || '', state: st, label: itemStateLabel(it),
    meta: meta.join(' · '), cost: priced ? cost : null, session: session, command: resumeCommand(thread),
  };
}

// The brief: the item's goal (its title when it has none) and constraints, who planned it and when.
export function briefText(it, brief) {
  return { text: String(it.input_prompt || it.goal || '').trim() || itemHeadline(it), constraints: (it.constraints || []).slice(),
    author: (brief && brief.author) || '', ts: (brief && brief.timestamp) || 0 };
}

// ---- Composer -----------------------------------------------------------------------------------

// What Resolve does on a thread root, said on its button: a question closes and the work after it may go on.
export function resolveKind(it) {
  if (it.role === 'human') return { label: 'Resolve', needNote: false, title: 'Close the question: the work after it may go on' };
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
  const resolve = it.role === 'human' ? 'Closes this question; the text in the box is kept as the conclusion.' + then
    : 'Sends the text in the box as your answer: the agent runs again with it.';
  return { resolve: resolve + ' The thread closes.', reject: 'Blocks this item with the text in the box as the reason.' + held };
}

// Whether the item takes a reply here and which buttons its state allows, in the order they are
// drawn (the primary one last). { visible, reason, placeholder, buttons: [{ act, label, kind, title }] }
// act: reply | fresh | session | drop | approve | reject. 'session' copies `command`.
export function composerModel(task, it, thread) {
  if (!it) return { visible: false, reason: '', buttons: [] };
  if (task.run === 'closed') return { visible: false, reason: 'The task is closed: it takes no replies.', buttons: [] };
  if (it.state === 'dropped') return { visible: false, reason: 'This item is dropped.', buttons: [] };
  if (it.review_state && it.state === 'blocked') {
    const needNote = it.review_state === 'human';
    return {
      visible: true, root: false, needNote,
      reason: needNote ? 'The final review needs your decision.' : 'The review is waiting for the planner.',
      placeholder: needNote ? 'Explain what should change in one more attempt…' : 'Add an optional note for one more attempt…',
      buttons: [{ act: 'drop', label: 'Drop', kind: 'ghost', title: 'Drop this item and its dependants' },
        { act: 'retry', label: 'Allow one attempt', kind: 'primary', needNote, title: needNote ? 'Retry once with your note' : 'Retry once' }] };
  }
  // a blocked planner item takes no replies either, but waits for a person: Retry (a fresh attempt count) or Drop
  if (isDirectorItem(it, task) && it.state === 'blocked') return { visible: true, reason: 'The ' + directorOf(task) + ' is blocked: retry or drop it.',
    placeholder: 'The ' + directorOf(task) + ' is blocked: retry or drop it (optional note)…', root: false, needNote: false,
    buttons: [{ act: 'drop', label: 'Drop', kind: 'ghost', title: 'Drop the item (the text is the reason): the harness plans anew' },
              { act: 'retry', label: 'Retry', kind: 'primary', title: 'Run the item again with a fresh attempt count (the text is a note)' }] };
  if (isDirectorItem(it, task)) return { visible: false, reason: 'Use the task conversation.', buttons: [] };
  const human = it.role === 'human';
  // a form card (a field a person fills) submits and closes it (question-card.js)
  const card = human && (it.output_form ? hasCard(it) : itemIO(it).outputForm.fields.length > 0);
  if (human && it.state === 'done') return { visible: false, reason: 'Answered.', buttons: [] };
  const ran = !!(thread && thread.turns.length);
  const command = thread ? resumeCommand(thread) : '';
  const b = [];
  if (it.state !== 'done') b.push({ act: 'drop', label: 'Drop', kind: 'ghost', title: 'Drop the item (the text is the reason)' });
  // a root waits for a person (a question): Reply is a comment, Resolve closes it with a note
  const root = human || !!it.waits_for;
  const proposal = root && thread ? thread.proposal : '';
  const kind = resolveKind(it);
  const does = root ? rootConsequences(task, it) : null;
  // Reply & resolve sends at once (no confirm): the text is the closing note, or the agent's proposed conclusion
  // when the box is empty; it sits next to Reply, after the other buttons
  const resolveBtn = root && !card && it.state !== 'done' ? { act: 'resolve', label: 'Reply & resolve', kind: '', proposal: proposal,
    needNote: kind.needNote, title: 'Manual override: ' + does.resolve + (proposal ? " With an empty box the note is the agent's proposed conclusion." : '') } : null;
  if (human && !card) b.push({ act: 'reject', label: 'Reject', kind: '', confirm: does.reject, title: 'Block the item with the text as the reason' });
  const sessionLost = root && !!(thread && thread.commentFailed && thread.commentFailed.resumeFailed);
  if ((ran && !root) || sessionLost) b.push({ act: 'fresh', label: 'Start fresh', kind: '', title: 'Reply in a new session instead of resuming the last one' });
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
export const OUTCOME_WORD = { done: 'report', blocked: 'blocked', running: 'working', ran: 'ended without a report' };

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
  if (act === 'retry') return opts.needNote && !text ? null : { endpoint: 'retry', body: text ? { note: text } : {} };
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
    all = itemsOf(task).filter(it => !isDirectorItem(it, task)).map(function(it) { return { value: '@' + it.key, label: it.key, hint: it.headline || it.title || '' }; });
  } else if (trigger === '#') {
    all = entriesOf(task).filter(function(e) { return e.id && e.action !== 'ITEM'; }).reverse().map(function(e) {
      return { value: e.id, label: e.id, hint: (e.action || '').toLowerCase() + ' · ' + cleanLead(summaryTitle(e.summary)) };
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

// Items that wait on a person: questions (not a director's) and blocked items (a blocked planner too:
// it waits for a retry or a drop).
export function needsYou(task) {
  return itemsOf(task).filter(function(it) {
    if (it.state === 'dropped') return false;
    return it.state === 'blocked' || (it.waits_for && !isDirectorItem(it, task));
  });
}

export function needsYouModel(task) {
  const its = needsYou(task);
  if (!its.length || task.run === 'closed') return null;
  return { count: its.length, label: plural(its.length, 'item') + (its.length === 1 ? ' waits' : ' wait') + ' for your reply',
    items: its.map(function(it) { return { key: it.key, title: itemHeadline(it) }; }) };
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

// The glyph of an outcome tone: a verdict's icon on a row, a micro-icon in a message
export const OUTCOME_ICON = { pass: '✓', fail: '✕', warn: '!' };

// A done item's outcome for the right timeline row, drawn as an icon: its `core` result, else its halting
// choice; a thread root's is its thread's (`thread_verdict`).
// { k, v, tone, icon } or null. The rest of its output is in the item's thread, not on the row.
export function rowVerdict(it) {
  const pick = resultRows(it).map(function(r) { return [r.f, r.value]; });
  pick.push([it.thread_verdict_field || LEGACY_RESULT_FIELD, it.thread_verdict]);
  for (let i = 0; i < pick.length; i++) {
    const f = pick[i][0], v = pick[i][1];
    if (v === undefined || v === null || v === '') continue;
    const s = formShowVal(v), tone = rowTone(f, s);
    if (tone) return { k: f.name, v: s, tone: tone, icon: OUTCOME_ICON[tone] };
  }
  return null;
}

// The one-line summary over the timeline: "6/6 done · $5.62 · 14m"; '' with no work items.
export function timelineSummary(task) {
  const its = itemsOf(task).filter(function(it) { return !isDirectorItem(it, task) && it.state !== 'dropped'; });
  if (!its.length) return '';
  const done = its.filter(function(it) { return it.state === 'done'; }).length;
  const cost = planCost(task);  // every run, planner and director included: the task header's figure
  const secs = runSecs((task && task.runs) || []);
  const parts = [done + '/' + its.length + ' done'];
  if (cost > 0) parts.push(fmtCost(cost));
  if (fmtSpan(secs)) parts.push(fmtSpan(secs));
  return parts.join(' · ');
}

// The task's run control and planner line (docs/design/interactive-planner.md §3.6), for the top bar and the Buddy dock: what it says,
// the single-axis `run` control (one button per run state: Start, Pause, Resume), whether the planner takes a message,
// and the drained flag. { state: 'draft' | 'running' | 'paused' | 'closed', status, input, drive: [{ act, label, change, kind }], drained }
export function taskDockModel(task) {
  const run = (task && task.run) || 'running';
  const person = !!(task && task.director === 'none');   // a person directs it: the planner wakes only on a message
  if (run === 'closed') {
    return { state: 'closed', status: 'Closed · ' + ((task && task.outcome) || 'RESOLVED'), input: false, drained: false,
      drive: [{ act: 'resume', label: 'Resume', change: { state: 'resume' }, kind: 'primary' }] };
  }
  if (run === 'paused') {
    return { state: 'paused', status: 'Paused · nothing new starts', input: false, drained: false,
      drive: [{ act: 'resume', label: '▶ Resume', change: { state: 'resume' }, kind: 'primary' }] };
  }
  if (run === 'draft') {
    return { state: 'draft', status: 'Draft · not started', input: true, drained: false,
      drive: [{ act: 'start', label: '▶ Start', change: { state: 'start' }, kind: 'primary' }] };
  }
  return { state: 'running', status: person ? 'Running · you direct it' : '', input: true,
    drained: !!(task && task.drained_waiting), drive: [{ act: 'pause', label: '⏸ Pause', change: { state: 'pause' }, kind: '' }] };
}

// The compact timeline has a row for each visible item, excluding director turns.
export function compactTimeline(task, openKey) {
  const counts = threadCounts(task);
  const its = itemsOf(task);
  const directors = new Set(its.filter(it => isDirectorItem(it, task)).map(it => it.key));
  const lastTs = {};
  entriesOf(task).concat(eventsOf(task)).forEach(function(e) {
    if (typeof e.item === 'string' && typeof e.timestamp === 'number') lastTs[e.item] = Math.max(lastTs[e.item] || 0, e.timestamp);
  });
  const firstRun = {};   // an item shows when its first run started, like its block in the story
  ((task && task.runs) || []).forEach(function(r) {
    if (r && r.item && r.started_at && (!firstRun[r.item] || r.started_at < firstRun[r.item])) firstRun[r.item] = r.started_at;
  });
  const title = function(k) { const i = itemByKey(task, k); return i ? itemHeadline(i) : k; };
  const detours = detourParents(task);
  const visible = its.filter(function(it) {
    if (directors.has(it.key)) return false;
    if (it.key === openKey) return true;
    if (it.state === 'dropped') return false;
    return true;
  });
  const ordered = logicalItemOrder(task, visible, detours);
  const rows = ordered.map(function(it) {
    const c = counts[it.key] || { count: 0, queued: 0 };
    const st = storyState(it);
    const detourOf = !it.parent ? (detours[it.key] || '') : '';
    let preview = '', tone = '';
    if (it.role === 'human' && it.waits_for) { /* flagged on the row: it asks you */ }
    else if (it.waits_for === 'answer' && it.question) { preview = 'Asks: ' + it.question; tone = 'amber'; }
    else if (it.queued) preview = 'waiting for the current turn';
    else if (c.queued) preview = plural(c.queued, 'reply') + ' queued · runs after this turn';
    else if (c.pending && (it.state === 'ready' || it.state === 'waiting')) preview = plural(c.pending, 'reply') + ' waiting for its turn';
    else if (it.result && st === 'blocked') { preview = it.result; tone = 'amber'; }   // the reason it stops; a finished item's report stays in its thread
    else if (it.state === 'waiting') {
      const left = (it.after || []).filter(function(k) { const d = itemByKey(task, k); return !d || d.state !== 'done'; });
      preview = left.length ? 'waits for ' + left.map(title).join(', ') : 'waiting';
    } else if (it.state === 'ready') preview = 'ready to start';
    const meta = it.queued ? 'queued' : st === 'running' ? 'working' : st === 'planned' ? (it.state === 'staged' ? displayItemState(it) : it.state === 'ready' ? 'ready' : 'planned')
      : firstRun[it.key] ? fmtClock(firstRun[it.key]) : lastTs[it.key] ? fmtClock(lastTs[it.key]) : '';
    const verdict = st === 'done' && it.role !== 'human' ? rowVerdict(it) : null;
    const { outputForm } = itemIO(it);
    const owes = st !== 'done' && st !== 'dropped' && it.role !== 'human'
      ? outputForm.fields.filter(function(x) {
        return !(x.locked !== undefined && x.locked) &&
          (outputForm.values[x.name] === undefined || outputForm.values[x.name] === '');
      }).map(function(x) { return x.name; }) : [];
    const facts = [];
    if (it.review) facts.push({ k: 'review', v: plural(it.review.rounds, 'round') });
    if (c.discussionCount > 0) facts.push({ k: 'replies', v: plural(c.discussionCount, 'reply') });
    if (it.state === 'waiting') {
      const left = (it.after || []).filter(function(k) { const d = itemByKey(task, k); return !d || d.state !== 'done'; });
      if (left.length) facts.push({ k: 'after', v: 'after ' + left.join(', ') });
    }
    const g = it.git;
    const diff = g && g.diff_ref && ((g.files || []).length || g.added || g.deleted)
      ? { item: it.key, files: plural((g.files || []).length, 'file'), added: g.added || 0, deleted: g.deleted || 0 } : null;
    return {
      // accept: a planned item says what it will check; once it works or ends, no text under its title
      // a question is the agent's to the person: no 'human' role pill
      kind: 'item', key: it.key, title: itemHeadline(it), role: it.role === 'human' ? '' : it.role || 'agent', st: st, meta: meta,
      preview: preview.replace(/`/g, ''), tone: tone, count: c.count, open: it.key === openKey,
      question: it.role === 'human',  // its marker is the question badge: ? while open, ✓ once resolved
      group: it.group || '', accept: st === 'done' || st === 'blocked' || st === 'running' ? '' : acceptLine(it),
      parent: directors.has(it.parent) ? '' : it.parent || detourOf, detour: !!detourOf,
      verdict: verdict, owes: owes, facts: facts, diff: diff,
    };
  });
  return nestRows(groupRows(rows), task);
}

// Put each item right after its parent container (work-item-forms.md §3.1) and give the rows `depth` (0 at the
// top) and `kids` (how many items a container holds, in all). A row whose parent is not shown keeps its place.
export function nestRows(rows, task) {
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
    if (task && sub.length) {
      const steps = reviewSteps(task, itemByKey(task, r.key));
      const order = new Map(steps.map((step, i) => [step.key, i]));
      if (order.size) sub.sort((a, b) => (order.get(a.key) ?? Infinity) - (order.get(b.key) ?? Infinity));
    }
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

// The item's first constraint (its acceptance criterion), '' when it has none.
export function acceptLine(it) {
  return String((it.constraints || [])[0] || '').trim().replace(/`/g, '');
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

// A form value or Git diff already has its own renderer. Keep only additional citations
// in the same scope, preserving distinct types and the original record's relation.
export function outputAttachments(records, rows, git, files = records.flatMap(entryFiles)) {
  const seen = new Set();
  const key = (type, value) => type + ':' + (type === 'pr' ? String(value).replace(/^#/, '') : value);
  for (const { f, value } of rows) {
    const field = withLegacy(f);
    for (const v of [].concat(value)) {
      if (v?.type === 'file') seen.add(key('file', v.value));
      else if (field.type === 'ref') seen.add(key(field.kind || 'file', v));
    }
  }
  if (git?.diff_ref) seen.add(key('file', git.diff_ref));
  if (git?.turn_diff_ref) seen.add(key('file', git.turn_diff_ref));
  const take = (type, value) => {
    const id = key(type, value);
    if (!value || seen.has(id)) return false;
    seen.add(id);
    return true;
  };
  return {
    files: files.filter(f => take('file', f.path)),
    refs: records.flatMap(e => e.refs || []).filter(r => r?.type && r.type !== 'file' && take(r.type, r.value)),
  };
}

// Files the thread produced or cites: each turn's report refs, the item's diff, the refs its
// replies quote or name. [{ path, from, diff }]
export function threadArtifacts(it, thread) {
  const out = [], seen = {};
  const add = function(path, from, diff) {
    if (!path || seen[path]) return;
    seen[path] = 1;
    out.push({ path: path, from: from, diff: !!diff, item: it.key, itemTitle: itemHeadline(it),
      kind: /\.log$/.test(path) ? 'log' : /handoff/.test(path) || /\.md$/.test(path) ? 'doc' : 'file' });
  };
  thread.turns.slice().reverse().forEach(function(t) {
    [t.report, t.blocked].forEach(function(e) {
      if (e) entryFiles(e).forEach(function(f) { if (!f.modified) add(f.path, 'turn ' + t.n); });
    });
  });
  const g = it.git;
  if (g && g.diff_ref && ((g.files || []).length || g.added || g.deleted)) add(g.diff_ref, '+' + (g.added || 0) + ' −' + (g.deleted || 0), true);
  thread.replies.forEach(function(r) {
    r.parts.forEach(function(p) { if (p.kind === 'quote' && p.src) add(p.src.split(' · ')[0], 'quoted'); });
    refsOfType(r.refs, 'file').forEach(function(path) { add(path, 'cited'); });
  });
  return out;
}

// The turn a Planner card points at: a record belongs to the turn that wrote it, a person's reply to the
// next turn (the one whose prompt carries it). null when no turn holds it (still pending, an agent's comment).
export function turnOfEntry(task, key, e) {
  if (!e || isAgentReply(e)) return null;
  const turns = itemThread(task, key).turns;
  const t = e.action === 'HUMAN_REPLY'
    ? turns.find(x => x.start.work?.from?.includes(e.id)) || turns.find(x => x.start.seq > e.seq)
    : turns.find(x => x.records.some(r => r.id === e.id));
  return t ? t.n : null;
}

// Input context handed to an item (or task): recorded prompt snapshots, declared source file refs
// (item refs, locked creator file inputs, task refs), and upstream `after` items.
// [{ kind: 'prompt'|'ref'|'after'|'field', path?, key?, label, note, field?, value?, locked? }]
// sel ({ turn, card }, a card picked on the thread): only that round's prompt (a reply, question or record has
// none). Upstreams, refs and locked fields are the item's current ones; no per-round snapshot is recorded.
export function inputContext(task, openKey, sel) {
  if (!task) return [];
  const out = [], seenPath = {}, seenKey = {};
  const addFile = function(kind, path, note) {
    const p = String(path || '').trim();
    if (!p || seenPath[p]) return;
    seenPath[p] = 1;
    out.push({ kind: kind, path: p, label: p.split('/').pop(), note: note || '' });
  };
  if (openKey) {
    const it = itemByKey(task, openKey);
    if (!it) return [];
    if (it.input_prompt && (!sel || sel.turn || sel.card?.kind === 'question')) {
      out.push({ kind: 'instruction', text: it.input_prompt });
    }
    // Recorded verbatim prompt snapshots (newest first)
    const prompts = eventsOf(task).filter(function(e) {
      return e.action === 'AGENT_STARTED' && e.item === openKey && e.prompt_ref;
    });
    // each is named like its turn in the thread; a comment turn is not numbered there
    const turnOf = {};
    itemThread(task, openKey).turns.forEach(function(t) { turnOf[t.id] = t.n; });
    const card = (sel && sel.card) || null;
    const only = !sel ? null : sel.turn ? Object.keys(turnOf).find(function(id) { return turnOf[id] === sel.turn; })
      : card && card.kind === 'comment' ? card.c.id : '';
    prompts.filter(function(e) { return !sel || e.id === only; }).reverse().forEach(function(e) {
      const name = isCommentStart(e) ? 'comment' : 'turn ' + turnOf[e.id];
      addFile('prompt', e.prompt_ref, [name, fmtClock(e.timestamp)].filter(Boolean).join(' · '));
    });
    // Upstream `after` items and active `next` activators (so staged steps show which step unlocks them)
    (it.after || []).forEach(function(depKey) {
      if (!depKey || seenKey[depKey]) return;
      seenKey[depKey] = 1;
      const dep = itemByKey(task, depKey);
      out.push({ kind: 'after', key: depKey, label: dep ? itemHeadline(dep) : depKey, note: 'after' });
    });
    itemsOf(task).forEach(function(u) {
      if (!u || u.key === openKey || u.state === 'dropped' || seenKey[u.key]) return;
      const chosen = itemNextTargets(u.next_chosen).indexOf(openKey) >= 0;
      const pendingNext = it.state === 'staged' && !isHaltedItem(u) && itemNextTargets(u.next).indexOf(openKey) >= 0;
      if (chosen || pendingNext) {
        seenKey[u.key] = 1;
        out.push({ kind: 'after', key: u.key, label: itemHeadline(u), note: 'next' });
      }
    });
    // Declared source file refs on the item
    (it.refs || []).forEach(function(r) {
      if (r && r.type === 'file' && r.value) addFile('ref', r.value, r.relation || 'ref');
      else if (r?.value) out.push({ kind: 'ref', ref: r });
    });
    // Task-level source file refs (inherited context)
    (task.refs || []).forEach(function(r) {
      if (r && r.type === 'file' && r.value) addFile('ref', r.value, r.relation || 'task');
    });
    fieldRows(it, true).forEach(function(r) {
      out.push({ kind: 'field', item: it.key, name: r.f.name, field: r.f, value: r.value, locked: true });
    });
    return out;
  }
  (task.refs || []).forEach(function(r) {
    if (r && r.type === 'file' && r.value) addFile('ref', r.value, r.relation || 'spec');
  });
  return out;
}

// One output field of `it` as a panel row; `summarized` when another field summarizes it (opened by default)
function outputRow(it, r) {
  const row = { kind: 'field', item: it.key, name: r.f.name, field: r.f, value: r.value, locked: false };
  if (isSummarized(r.f, (it.output_form || it.form)?.fields)) row.summarized = true;
  return row;
}

// Output of the open item (or whole task on main view): its diff entry (if any) + its own non-diff
// artifacts. Does not include other items' artifacts when an item is selected.
// [{ kind: 'diff', item, files, added, deleted } | { kind: 'file', path, label, note, fileKind }
//  | { kind: 'field', item, name, field, value, locked }]
// sel ({ turn, card }): that round's own output only, see roundOutput.
export function outputContext(task, openKey, artifacts, sel) {
  if (sel) return roundOutput(task, openKey, sel);
  const out = [];
  const arts = (artifacts || []).filter(function(a) { return !a.diff; });
  if (openKey) {
    const it = task ? itemByKey(task, openKey) : null;
    const g = it && it.git;
    if (g && g.diff_ref && ((g.files || []).length || g.added || g.deleted)) {
      out.push({ kind: 'diff', item: it.key, files: plural((g.files || []).length, 'file'), added: g.added || 0, deleted: g.deleted || 0 });
    }
    if (!it) return out;
    const rows = fieldRows(it);
    const reports = entriesOf(task).filter(e => e.item === openKey && ['REPORT', 'BLOCKED'].includes(e.action));
    const files = arts.filter(a => a.item === openKey);
    const extra = outputAttachments([it.output || {}, ...reports], rows, g, files);
    extra.files.forEach(a => out.push({ kind: 'file', path: a.path, label: a.path.split('/').pop(),
      note: a.kind === 'log' ? 'log' : /handoff/.test(a.path) ? 'handoff' : '', fileKind: a.kind || 'file' }));
    extra.refs.forEach(ref => out.push({ kind: 'ref', ref }));
    rows.forEach(r => out.push(outputRow(it, r)));
    return out;
  }
  if (task) {
    const by = {};
    let pick = null;
    itemsOf(task).forEach(function(it) {
      if (isDirectorItem(it, task) || !(it.git && it.git.diff_ref && (it.git.files || []).length)) return;
      if (task.worktree || task.merge) pick = it;
      else (it.git.files || []).forEach(function(f) {
        const p = typeof f === 'string' ? f : f && f.path;
        if (!p) return;
        if (!by[p]) by[p] = { added: 0, deleted: 0 };
        by[p].added += (typeof f === 'object' && f ? f.added || 0 : 0);
        by[p].deleted += (typeof f === 'object' && f ? f.deleted || 0 : 0);
      });
    });
    if (pick) {
      Object.keys(by).forEach(function(k) { delete by[k]; });
      (pick.git.files || []).forEach(function(f) {
        const p = typeof f === 'string' ? f : f && f.path;
        if (p) by[p] = { added: typeof f === 'object' && f ? f.added || 0 : 0, deleted: typeof f === 'object' && f ? f.deleted || 0 : 0 };
      });
    }
    const keys = Object.keys(by);
    if (keys.length) {
      out.push({
        kind: 'diff', item: '', files: plural(keys.length, 'file'),
        added: keys.reduce(function(n, k) { return n + by[k].added; }, 0),
        deleted: keys.reduce(function(n, k) { return n + by[k].deleted; }, 0),
      });
    }
  }
  arts.forEach(function(a) {
    out.push({ kind: 'file', path: a.path, label: a.path.split('/').pop(), note: a.item || '', fileKind: a.kind || 'file' });
  });
  if (task) itemsOf(task).forEach(function(it) {
    fieldRows(it).forEach(function(r) {
      out.push({ ...outputRow(it, r), note: itemHeadline(it) });
    });
  });
  return out;
}

// What one picked round produced, from its own records (never the latest round's values). A run: its report's
// fields, files and immutable turn_diff_ref. The cumulative item diff can be overwritten by later runs,
// so it belongs to the item-level panel only. A question: its answer fields. A reply or record: what its record carries. No diff for those.
function roundOutput(task, key, sel) {
  const it = task ? itemByKey(task, key) : null;
  if (!it) return [];
  const out = [], card = sel.card || {};
  const turn = sel.turn ? itemThread(task, key).turns.find(function(t) { return t.n === sel.turn; }) || null : null;
  let records = [], rows = [];
  if (turn) {
    const g = turn.git;
    // a run that changed nothing carries the previous run's turn_diff_ref along (turn_files: 0)
    if (g && g.turn_diff_ref && g.turn_files !== 0) {
      out.push({ kind: 'diff', item: it.key, path: g.turn_diff_ref, turn: turn.n,
        files: g.turn_files ? plural(g.turn_files, 'file') : 'Files' });
    }
    records = [turn.report, turn.blocked].filter(Boolean);
    rows = reportFieldRows(it, turn.report);
  } else if (card.kind === 'question') {
    const answer = ((card.thread || {}).card || {}).output;
    const e = (answer && answer.e) || null;
    records = e ? [e] : [];
    rows = e && e.form ? reportFieldRows(it, e) : fieldRows(it);
  } else if (card.kind === 'reply' || card.kind === 'record') {
    const e = card.kind === 'reply' ? card.r.e : card.e;
    records = [e];
    rows = reportFieldRows(it, e);
  }
  const extra = outputAttachments(records, rows, turn?.git);
  extra.refs.forEach(ref => out.push({ kind: 'ref', ref }));
  extra.files.filter(f => !f.modified).forEach(f => {
    out.push({ kind: 'file', path: f.path, label: f.path.split('/').pop(), note: '',
      fileKind: /\.log$/.test(f.path) ? 'log' : /handoff/.test(f.path) || /\.md$/.test(f.path) ? 'doc' : 'file' });
  });
  rows.forEach(function(r) {
    out.push(outputRow(it, r));
  });
  return out;
}

// The one line a folded turn shows: its outcome's headline.
export function turnHeadline(t) {
  const e = t.report || t.blocked;
  return e ? summaryTitle(e.summary) : t.failure ? splitSummary(String(t.failure.reason || t.failure.subtype || '').trim()).head : '';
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

// Who the docked composer of a thread root can write to; a role-less root offers waking the director.
export function branchReplyTargets(task, root) {
  var list = itemsOf(task).filter(function(x) {
    return x.role !== null && !isDirectorItem(x, task) && branchRoot(task, x.key) === root && composerModel(task, x, null).visible;
  }).map(function(x) { return { key: x.key, role: x.role || '', title: itemHeadline(x) }; });
  var rootItem = itemByKey(task, root);
  if (rootItem && rootItem.role === null && composerModel(task, rootItem, null).visible) {
    list.unshift({ key: root, role: directorOf(task), title: 'Wake ' + directorOf(task) + ' for this branch' });
  }
  return list;
}
