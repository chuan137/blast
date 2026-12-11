// Conversation containers on the main thread (docs/design/conversation-containers.md): what a person
// said and what it set off, as one block. Pure functions of the board data: `groupConversations` moves
// the members of a story (board.js storyItems) into `{kind: 'conv'}` entries.

import { itemHeadline } from './item-io.js';
import { entriesOf, eventsOf, itemsOf, isCommentRun, isDirectorItem, activePlanRuns, sourcesSince } from './board.js';
import { speakerModel, workTurnThread } from './models.js';
import { cleanLead, renderLead, renderInline, summaryText, summaryTitle } from './text.js';
import { fmtClock, fmtFull, isOpen } from './format.js';

const HUMAN = 'human';

// The records that trigger a run: `work.from`, or the reply a comment turn answers (it has no `from`)
function sourcesOf(start) {
  const w = start.work || {};
  if (w.from && w.from.length) return w.from;
  return isCommentRun(start) && w.reply ? [w.reply] : [];
}

// Which conversation each record and item belongs to. A conversation exists where the board names a
// record as a run's source (`work.from`), or for a person's message no run has read yet that is new
// enough to tell: it carries `card`, or follows the board's first `work.from` / `card`. An older board
// has none.
// -> { convs: [conv], owner: {recordId: conv}, itemConv: {itemKey: conv} }, conv = { id, root, words,
//    items, watched, starts, reports, pendingWake, unread, unseen, follows }
export function conversations(task) {
  const byKey = {}, owner = {}, itemConv = {}, convs = [], routing = {};
  itemsOf(task).forEach(function(it) { byKey[it.key] = it; });
  const director = (key) => !!byKey[key] && isDirectorItem(byKey[key], task);
  const records = entriesOf(task).concat(eventsOf(task)).sort(function(a, b) { return (a.seq || 0) - (b.seq || 0); });

  const named = {}, readers = [];
  const firstNew = sourcesSince(task);
  records.forEach(function(r) {
    if (r.action !== 'AGENT_STARTED') return;
    if (!isCommentRun(r)) readers.push(r);
    const from = (r.work || {}).from || [];
    from.forEach(function(id) { named[id] = 1; });
  });

  // a person's own words: a message to the director, or their answer to a question
  const isMessage = (r) => r.action === 'HUMAN_REPLY' && !r.agent && director(r.item);
  const isAnswer = (r) => !!byKey[r.item] && byKey[r.item].role === HUMAN && r.author === HUMAN && !r.agent
    && (r.action === 'REPORT' || (r.action === 'HUMAN_REPLY' && !r.open));
  const unread = (r) => !named[r.id] && (!!r.card || (r.seq || 0) > firstNew) && !readers.some(function(s) {
    const asker = byKey[r.item] && (byKey[r.item].parent || byKey[r.item].by);
    return (s.seq || 0) > (r.seq || 0) && (director(s.item) || s.item === asker);
  });

  const claim = (key, conv) => { if (conv && key && byKey[key] && !director(key) && !itemConv[key]) itemConv[key] = conv; };
  const open = {};      // start id -> { start, conv }: runs open at this point of the board
  const lastRun = {};   // item key -> conv of its latest run
  let wake = null;      // the conversation of a WAKE the director has not run on yet
  let woken = false;    // a WAKE the director has not run on yet, whoever's it is
  // the director's last run until it reports or yields, and who followed each of its YIELDs
  let unfinished = null;
  const yielded = {};
  // `watched`: items of a run that several conversations share; each waits for them, one draws them
  const watching = (key) => convs.filter(function(c) { return c.watched.indexOf(key) >= 0; });
  const watch = (c, key) => { if (byKey[key] && !director(key) && c.watched.indexOf(key) < 0) c.watched.push(key); };
  const inRun = (key, author) => Object.values(open).filter(function(o) {
    return o.start.item === key && (!author || o.start.author === author);
  }).pop();

  records.forEach(function(r) {
    let conv = null;
    if (isMessage(r) || isAnswer(r)) {
      conv = (r.reply_to && owner[r.reply_to]) || (isAnswer(r) && itemConv[r.item]) || null;
      const fresh = named[r.id] || unread(r);
      if (!conv && fresh) { conv = { id: r.id, root: r, words: [], items: [], watched: [], starts: [], reports: [], pendingWake: false, unread: false, unseen: false, follows: null, routing: routing }; convs.push(conv); }
      if (!conv) return;
      conv.words.push(r);
      if (unread(r)) conv.unread = true;
      if (isAnswer(r)) claim(r.item, conv);
    } else if (r.action === 'AGENT_STARTED') {
      const src = sourcesOf(r).map(function(id) { return owner[id]; }).filter(Boolean);
      conv = src[src.length - 1] || null;
      // messages read by one run keep their own cards; those with nothing of their own follow this one
      if (conv) {
        conv.follows = null;
        src.forEach(function(other) { if (other !== conv && !other.reports.length && !other.items.length) other.follows = conv; });
      }
      if (!conv && r.resumes && r.resumes.yielding) conv = owner[r.resumes.yielding] || null;
      if (!conv && director(r.item)) conv = wake;
      if (!conv && director(r.item) && !isCommentRun(r) && unfinished) conv = unfinished.convs[unfinished.convs.length - 1] || null;
      if (!conv && !director(r.item)) conv = itemConv[r.item] || null;
      // one wake of the director answers every branch that ended since its last run: they all follow this one
      let also = watching(r.item);
      if (director(r.item) && !isCommentRun(r)) {
        // a WAKE, or no worker left running: this run is the director's look at what ended, whatever else it reads
        const looks = woken || !Object.values(open).some(function(o) { return !director(o.start.item); });
        also = [].concat(
          looks ? convs.filter(function(c) { return c.pendingWake || c.unseen; }) : [],
          (r.resumes && yielded[r.resumes.yielding]) || [],   // resumed after a question: the same followers
          unfinished ? unfinished.convs : [],                 // retried after a failed or stopped run
        ).filter(function(c, i, all) { return all.indexOf(c) === i; });
        wake = null; woken = false;
        // a run that only reads, with a worker still out, leaves the ended branches to the wake to come
        if (looks) convs.forEach(function(c) { c.pendingWake = false; c.unseen = false; });
      }
      also = also.filter(function(c) { return c !== conv; });
      if (conv) { conv.starts.push(r); claim(r.item, conv); }
      also.forEach(function(c) { c.starts.push(r); });
      open[r.id] = { start: r, conv: conv, also: also };
      if (director(r.item) && !isCommentRun(r)) unfinished = { id: r.id, convs: also.concat(conv || []) };
      lastRun[r.item] = conv;
    } else if (r.action === 'AGENT_FINISHED') {
      conv = (open[r.started] || {}).conv || null;
      delete open[r.started];
    } else if (r.action === 'WAKE') {
      conv = owner[(r.why || {}).basis_id] || null;
      woken = true;
      if (conv) { wake = conv; conv.pendingWake = true; }
      convs.forEach(function(c) { if (c.unseen) c.pendingWake = true; });
    } else if (r.action === 'ITEM') {
      conv = (r.under && owner[r.under]) || itemConv[r.parent] || itemConv[r.by]
        || (inRun(r.by) || {}).conv || null;
      claim(r.key, conv);
      ((inRun(r.by) || {}).also || []).concat(watching(r.parent), watching(r.by)).forEach(function(c) { watch(c, r.key); });
    } else if (r.item) {
      const run = inRun(r.item, r.author);
      conv = run ? run.conv : itemConv[r.item] || (director(r.item) ? lastRun[r.item] : null) || null;
      if (conv && r.action === 'YIELD') (r.children || []).forEach(function(k) { claim(k, conv); });
      if (run && unfinished && run.start.id === unfinished.id && (r.action === 'REPORT' || r.action === 'YIELD')) {
        if (r.action === 'YIELD') yielded[r.id] = unfinished.convs;
        unfinished = null;
      }
      ((run || {}).also || []).forEach(function(c) {
        if (r.action === 'REPORT' && r.author !== HUMAN) c.reports.push(r);
        if (r.action === 'YIELD') (r.children || []).forEach(function(k) { watch(c, k); });
      });
    } else if (r.action === 'RETRY' || r.action === 'DROP') {
      const mine = Object.values(open).filter(function(o) { return o.start.author === r.author; }).pop();
      conv = mine ? mine.conv : null;
    }
    if (conv && r.id) owner[r.id] = conv;
    if (conv && r.action === 'REPORT' && r.author !== HUMAN) conv.reports.push(r);
    // what a worker ended with and the director has not run since
    const ended = r.action === 'AGENT_FINISHED' ? (records.find(function(s) { return s.id === r.started; }) || {}).item : r.item;
    if ((r.action === 'AGENT_FINISHED' || r.action === 'REPORT' || r.action === 'BLOCKED')
        && ended && !director(ended) && byKey[ended] && byKey[ended].role !== HUMAN) {
      watching(ended).concat(conv || []).forEach(function(c) { c.unseen = true; });
    }
  });

  Object.keys(itemConv).forEach(function(k) { if (itemConv[k].items.indexOf(k) < 0) itemConv[k].items.push(k); });
  return { convs: convs, owner: owner, itemConv: itemConv };
}

// The conversation whose work answers `conv` (itself, unless one run read it with a later message)
export function convHandler(conv) { return conv.follows ? convHandler(conv.follows) : conv; }

// The items a conversation waits for: its own and those of a run it shares
function convItems(task, conv) {
  return itemsOf(task).filter(function(i) { return conv.items.indexOf(i.key) >= 0 || conv.watched.indexOf(i.key) >= 0; });
}

// Whether any worker item of the task is running or about to
function workersOut(task) {
  return itemsOf(task).some(function(i) {
    return !isDirectorItem(i, task) && i.role !== HUMAN && (i.state === 'running' || i.state === 'ready');
  });
}

// How a conversation stands: 'you' (a person decides) | 'blocked' | 'running' | 'waiting' | 'done'
export function convState(task, c) {
  if (!isOpen(task)) return 'done';
  const conv = convHandler(c);
  const its = convItems(task, conv);
  const last = conv.starts[conv.starts.length - 1];
  const directorBlocked = !!last && itemsOf(task).some(function(i) {
    return i.key === last.item && i.state === 'blocked' && isDirectorItem(i, task);
  });
  if (its.some(function(i) { return i.waits_for && i.state !== 'done' && i.state !== 'dropped'; })) return 'you';
  if (directorBlocked || its.some(function(i) { return i.state === 'blocked'; })) return 'blocked';
  if (convRunKeys(task, conv).length) return 'running';
  const queued = its.some(function(i) { return i.state === 'running' || i.state === 'ready' || i.state === 'waiting'; });
  // an unseen result whose WAKE is still to come: other workers are out, or the task just went idle
  const wakeDue = conv.unseen && !task.wakes_stopped && (workersOut(task)
    || ((task.idle === 'drained' || task.idle === 'stuck') && !task.drained_waiting));
  const owed = (conv.unread || conv.pendingWake || wakeDue) && task.director !== 'none';
  return task.run === 'running' && (queued || owed) ? 'waiting' : 'done';
}

// The active runs owned by a conversation
function convRuns(task, conv) {
  return activePlanRuns(task).map(function(x) { return x.run; }).filter(function(run) {
    return conv.starts.some(function(s) {
      return s.item === run.item && Math.abs((s.timestamp || 0) - (run.started_at || 0)) < 2;
    });
  });
}

export function convRunKeys(task, conv) {
  return convRuns(task, conv).map(run => (run.item || '') + ':' + (run.started_at || 0));
}

// The story with each conversation's blocks and lines moved into one `{kind: 'conv', ts, conv, members}`
// entry, placed at the time of the message that started it. -> { story, convs }
export function groupConversations(task, story) {
  const found = conversations(task);
  if (!found.convs.length) return { story: story, convs: [] };
  const entry = {};
  found.convs.forEach(function(c) { entry[c.id] = { kind: 'conv', ts: c.root.timestamp || 0, n: -1, conv: c, members: [] }; });
  const convOf = function(x) {
    if (x.kind === 'block') return found.itemConv[x.it.key];
    return x.e && found.owner[x.e.id];
  };
  const nested = {};
  Object.keys(story.nested).forEach(function(k) { nested[k] = story.nested[k].slice(); });
  // a block or line, then the questions hanging under it; `covered` ones (the Result card) stay where they are
  const take = function(x, into) {
    const under = x.kind === 'block' ? 'item:' + x.it.key : x.e ? 'msg:' + x.e.id : '';
    // a person's message is the container's head, not a line inside it
    if (!(x.kind === 'planner-msg' && into.conv.words.indexOf(x.e) >= 0)) into.members.push(x);
    (nested[under] || []).forEach(function(q) { take(q, into); });
    delete nested[under];
  };
  const keep = function(x) {
    const c = !x.covered && convOf(x);
    if (!c) return true;
    if (x.logic) c.routing[x.e.id] = 1;   // one set for all: a shared run's note is no result for any
    take(x, entry[c.id]);
    return false;
  };
  const past = story.past.filter(keep);
  const future = story.future.filter(keep);
  Object.keys(nested).forEach(function(under) {
    nested[under] = (nested[under] || []).filter(keep);
    if (!nested[under].length) delete nested[under];
  });
  found.convs.forEach(function(c) { past.push(entry[c.id]); });
  past.sort(function(a, b) { return (a.ts - b.ts) || (a.n - b.n); });
  const closing = story.closing && (story.closing.report || story.closing.resolve);
  return { resultOwner: closing && found.owner[closing.id], story: Object.assign({}, story, { past: past, future: future, nested: nested }), convs: found.convs };
}

// The conversations that turned done since `prev` ({id: state}; null on the first look, which reports
// none). `told` keeps the ids already reported, so each is reported once. -> { states, done: [conv] }
export function finishedConversations(task, convs, prev, told) {
  const states = {}, done = [];
  convs.forEach(function(c) {
    states[c.id] = convState(task, c);
    if (prev && states[c.id] === 'done' && prev[c.id] !== 'done' && !told[c.id]) { told[c.id] = 1; done.push(c); }
  });
  return { states: states, done: done };
}

// A conversation's one-line name: what the person said first
export function convTitle(conv) { return String(summaryTitle(conv.root.summary) || '').trim() || conv.root.item; }

// What a finished conversation came to: the director's last report, else the last agent report
export function convResult(task, conv) {
  const mine = conv.reports.filter(function(e) { return !conv.routing[e.id]; });   // not a dispatch note
  const own = mine.filter(function(e) { return itemsOf(task).some(function(i) { return i.key === e.item && isDirectorItem(i, task); }); });
  const rep = own[own.length - 1] || mine[mine.length - 1];
  return rep ? String(summaryTitle(rep.summary) || '').trim() : '';
}

// The model the Conv component draws; `members` are the stream blocks the page built for the entries
export function renderConv(task, conv, members, closing) {
  const st = convState(task, conv), work = convHandler(conv);
  const need = convItems(task, work).filter(function(i) {
    return i.state !== 'done' && i.state !== 'dropped' && (i.waits_for || i.state === 'blocked');
  })[0];
  const result = st === 'done' ? convResult(task, work) : '';
  const recipient = conv.root.action === 'HUMAN_REPLY' && itemsOf(task).find(it =>
    it.key === conv.root.item && isDirectorItem(it, task));
  const instruction = recipient ? { text: convTitle(conv), tip: summaryText(conv.root.summary) } : null;
  if (closing || (recipient && !work.items.length && !work.watched.length)) {
    const thread = closing ? closing.thread : workTurnThread(task, recipient, conv.root);
    const handledWith = work === conv ? '' : convTitle(work);
    return { kind: 'story', model: {
      key: recipient?.key, speaker: recipient && speakerModel({ author: recipient.role }), title: result,
      meta: fmtClock(conv.root.timestamp), running: st === 'running', ...closing,
      thread, handledWith, tip: handledWith ? 'Handled together with “' + handledWith + '”' : undefined, eid: 'conv:' + conv.id, cls: closing ? 'conv is-result' : 'conv', st, label: instruction,
      attrs: { 'data-conv-state': st, 'data-conv-items': conv.items.join(' ') },
      anchors: [...new Set(conv.words.concat(work.reports).map(e => e.id).concat(closing?.anchors || []))],
    } };
  }
  return { kind: 'conv', model: {
    id: conv.id, eid: 'conv:' + conv.id, st: st, task: task, items: conv.items.slice(),
    // closed, the container answers for the records of the blocks it hides (deep links)
    anchors: conv.words.map(function(w) { return w.id; }).concat(...members.map(function(m) { return (m.model && (m.model.anchors || [m.model.eid])) || []; })).filter(Boolean),
    instruction,
    speaker: speakerModel(recipient ? { author: recipient.role } : conv.root), time: fmtClock(conv.root.timestamp), timeTitle: fmtFull(conv.root.timestamp),
    words: conv.words.map(function(w) { return { id: w.id, html: renderLead(cleanLead(summaryText(w.summary))) }; }),
    busy: [...new Set(convRuns(task, work).map(run => run.role || run.author || 'agent'))].join(', '),
    need: need ? { key: need.key, title: itemHeadline(need) } : null,
    resultHtml: result ? renderInline(result) : '',
    handledWith: work === conv ? '' : convTitle(work),
    canReply: isOpen(task) && task.director !== 'none',
    members: members,
  } };
}

// The completion ticker's queue: every finished conversation is shown once, one at a time, each for at
// most 15 seconds. `view.show(conv, dismiss)` / `view.hide()` draw it; `timers` has setTimeout/clearTimeout.
// push(taskId, convs) is called on every look at a task; another task's conversations wait for theirs.
export function createTicker(view, timers) {
  const queues = {};
  let current = '', shown = false, timer = null;
  const dismiss = () => { timers.clearTimeout(timer); shown = false; view.hide(); next(); };
  const next = () => {
    const conv = !shown && (queues[current] || []).shift();
    if (!conv) return;
    shown = true;
    view.show(conv, dismiss);
    timer = timers.setTimeout(dismiss, 15000);
  };
  return { push: function(taskId, convs) {
    if (taskId !== current) { timers.clearTimeout(timer); shown = false; view.hide(); current = taskId; }
    queues[taskId] = (queues[taskId] || []).concat(convs);
    next();
  } };
}

// A Buddy chat turn as a conversation (it is never on the board; buddy.jsonl is its whole record)
export function buddyConversation(taskId, turn) {
  const key = taskId + ':' + (turn.id || '') + ':' + (turn.ts || '');
  return { id: 'buddy:' + key, key: key, ts: turn.ts || 0, question: turn.question || '', answer: turn.answer || '',
    st: turn.answer ? 'done' : 'running' };
}
