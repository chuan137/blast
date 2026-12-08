// Thread model builders: turn board data into the plain models the stream components draw.
// Pure apart from `fileModel`, which the page owns (it knows the open project) and injects.

import * as B from './board.js';
import * as T from './text.js';
import * as F from './format.js';
import { OUTCOME_ICON, fmtSpan, threadCounts, itemThread, threadArtifacts, composerModel, runResumeCommand, resolveKind } from './thread.js';
import { formShowVal, formTone, isEmpty, isFileValue, isShort, resultRows, fieldRows, reportFieldRows, isBodyField, isCompactField } from './fields.js';
import { hasCard, cardOpen } from './cards.js';
import { LEGACY_RESULT_FIELD } from './legacy-fields.js';
import { isDirector, directorOf, verdictField } from './fleet.js';
const { FOLDED, activePlanRuns, currentBlock, changeText, countItems, entriesOf, entryFiles, entryKind, itemActions, itemByKey, itemsOf, lastOf, planCost, planItems, runModelName, runWho, storyState, timelineOf, workItemsOf } = B;
const { cleanLead, escapeHtml, headline, hasRef, renderInline, renderLead, renderRich, splitSummary, summaryPoints, summaryText, summaryTitle } = T;
const { fmtClock, fmtFull, plural, relTime, shortAge, statusLabel, statusDot, taskLabel, isOpen } = F;

let fileModel = (f) => f;
export function setModelHost(host) { if (host.fileModel) fileModel = host.fileModel; }

// ---- The story line: one block per work item, in time order -----------------------------------
// A block holds the item's runs, its REPORT / BLOCKED / reply and the notes its runs wrote.
// Blocks sit where their first run started; items nothing has started yet follow at the end
// as "planned". Harness bookkeeping (ITEM, RETRY) folds into blocks; DROP is one quiet line.
export var ROLE_HUE = { planner: '#4f7cf5', explorer: '#8b5cf6', implementer: '#2fa36b', reviewer: '#d9528b', human: '#f59e0b' };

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
  if (!isOpen(task)) return '';
  var its = itemsOf(task), you = its.filter(function(i) { return i.waits_for; });
  if (task.held) return 'held: nothing new starts until a person releases the task (' + escapeHtml(task.held) + ')';
  if (you.length) return 'you ' + you.map(function(i) {
    return 'answer <b>' + escapeHtml(i.key) + '</b>';
  }).join(', ');
  if ((task.runs || []).some(function(r) { return r.active; })) return '';
  if (task.run === 'draft') {
    var tid = escapeHtml(task.label || task.id || 'TASK');
    return 'not started yet — set Run to Running in the Audit settings, or run <code>blast set ' + tid + ' --run running</code>';
  }
  var ready = its.filter(function(i) { return i.state === 'ready'; });
  if (ready.length) return 'the scheduler starts ' + ready.map(function(i) { return escapeHtml(i.key); }).join(', ');
  if (task.director === 'none') return its.length ? '' : 'add items with <code>blast bb add</code>';   // a person directs it
  if (!its.length) return task.kind === 'manual' ? 'add items with <code>blast bb add</code>' : 'the ' + directorOf(task) + ' plans the task';
  if (task.idle) return 'the ' + directorOf(task) + ' decides what comes next (' + escapeHtml(task.idle) + ')';
  return '';
}

// The end of the stream, when no agent is running: what the open task waits for.
export function renderPlanTail(task) {
  if (activePlanRuns(task).length || !isOpen(task)) return '';
  var next = planNext(task);
  var items = planItems(task), lastTs = items.length ? items[items.length - 1].ts : 0;
  var untagged = task.run === 'draft';
  var label = (task.waiting_on_person || []).length ? 'Waiting for you' : task.held ? 'Held' : untagged ? 'Not started' : next ? 'Next' : 'Idle';
  return eventRow({
    cls: 'is-live', icon: 'dots', label: label, expandable: false,
    headHtml: next || (lastTs ? '<span data-since="' + lastTs + '" data-prefix="last activity ">last activity ' + relTime(lastTs) + '</span>' : ''),
  });
}

// First semantic outcome field of a done item (pass / fail / warn, e.g. verdict=pass|fail, recommendation=rework),
// rendered inline as a tiny icon right before the `↳` output text on the main timeline. null when none.
export { formShowVal, formTone };
export function storyOutcome(it) {
  if (!it.form) return null;
  var rows = fieldRows(it);
  for (var i = 0; i < rows.length; i++) {
    var s = formShowVal(rows[i].value);
    if (!isShort(s)) continue;
    var tone = formTone(rows[i].f, s);
    if (tone) return { k: rows[i].f.name, v: s, tone: tone, icon: OUTCOME_ICON[tone] || '' };
  }
  return null;
}

function prependOutcome(html, out) {
  if (!out || !html) return html;
  var tip = escapeHtml(out.k + ': ' + out.v);
  var badge = '<i class="msg-verdict is-' + out.tone + '" data-field="' + escapeHtml(out.k) + '" title="' + tip + '" aria-label="' + tip + '">' + out.icon + '</i> ';
  return /^<div class="rich"><p>/.test(html) ? html.replace(/^<div class="rich"><p>/, '<div class="rich"><p>' + badge)
    : /^<p>/.test(html) ? html.replace(/^<p>/, '<p>' + badge)
    : badge + html;
}

// The icons of a block's branch questions
function askRefs(b) {
  return (b.asks || []).map(function(a) {
    return { key: a.it.key, parent: a.it.parent, state: a.state, title: a.it.title || a.it.key };
  });
}

// The head line of a role-less thread root's card: a branch mark and its key
export function containerSpeaker(task, it, st) {
  return { person: false, container: true, name: it.key, hue: 'var(--text-sub)', title: 'Branch ' + it.key };
}

// A work item's block. The task's Result is not one of these: renderResultCard draws it.
export function renderStoryBlock(task, b) {
  // a role-less thread root (docs/design/work-item-ui-unification.md §4.6) is headed as a container, not as an
  // agent; it reads as its thread's state and shows the thread's latest takeaway, rolled-up diff and replies
  var root = B.isThreadRoot(b.it);
  var it = b.it, st = b.st || (root ? B.threadStoryState(task, it) : storyState(it)), role = it.role || 'agent', runs = b.runs, run = runs[runs.length - 1];
  var speaker = root ? '' : role;
  var rep = lastOf(b.entries, 'REPORT'), blk = currentBlock(b.entries), reply = lastOf(b.entries.filter(function(e) { return !e.agent; }), 'HUMAN_REPLY');
  // An item that ran and wrote BLOCKED is auto-dropped when a director closes the task;
  // keep it as 'blocked' so the story shows what it hit instead of striking it through.
  if (st === 'dropped' && blk) st = 'blocked';
  // a planner turn that closed the task (a reopened task still shows it) is not routing
  var isLogic = isDirector(role, task) && st === 'done' && !((rep && rep.close) || it.final);
  var isReady = st === 'planned' && it.state === 'ready';
  var isStaged = st === 'planned' && it.state === 'staged';
  var text = function(s) { return renderLead(cleanLead(String(s || '').trim())); };
  // planned work says whether it is ready, waiting or staged; the rest says how it stands
  var plannedTag = isReady ? 'ready' : isStaged ? 'staged' : 'waiting';   // whether it can start now
  var tag = { blocked: 'blocked', dropped: 'dropped', running: '', done: '',
    planned: plannedTag }[st];   // running shows its live indicator in the reply preview area; an item that waits for a person says so with its ! marker alone
  var stateTip = { planned: isReady ? 'Ready' : isStaged ? 'Staged' : 'Planned', running: 'Working', done: 'Done',
    blocked: 'Blocked', dropped: 'Dropped',
    you: 'Needs your answer' }[st] || st;

  var question = role === 'human';
  var asker = question ? askerOf(task, it) : null;
  // The main timeline is a clean line of what happened: one line per item (the head of its latest outcome) and
  // the link into its thread. Everything else that belongs to the item (the full report or block, earlier
  // attempts, the brief, changes, the conversation) lives in that thread. A task's result is the
  // exception: it is the answer, shown whole. A done step keeps only its file icons, bare, on its first line.
  // a report no longer repeats the title: the CLI warns when it does, so the line shows the text as written
  var noTitle = function(s) { return cleanLead(String(s || '').trim()); };
  var head = function(s) { return text(splitSummary(noTitle(s)).head); };
  // a record's summary {title, points}: the compact line is its title (the points are in the thread)
  var titleOf = function(summary) { return text(noTitle(summaryTitle(summary))); };
  var body = '', files = [], answer = null;
  var qThread = question ? itemThread(task, it.key) : null;
  var commentBusy = !!(question && cardOpen(it) && qThread && qThread.commentInFlight);
  var card = question && cardOpen(it) && !commentBusy;   // an open question with a form: drawn unless a comment turn is in flight
  if (root && st !== 'done' && st !== 'dropped' && st !== 'blocked') {
    var latest = B.threadTakeaway(task, it);   // an open thread: its latest step's takeaway
    body = latest ? titleOf(latest.summary) : '';
  } else if (st === 'running') {
    var note = lastOf(b.entries.filter(function(e) { return !FOLDED[e.action]; }));
    body = note ? escapeHtml(noTitle(summaryTitle(note.summary))) : '';
    // a reopened item (a reply or resume) keeps its prior report above the live indicator until a newer note replaces it
    if (!note && rep && !isLogic) { body = titleOf(rep.summary); files = entryFiles(rep); }
  } else if (st === 'planned' && rep && !isLogic) {
    body = titleOf(rep.summary); files = entryFiles(rep);   // reopened to ready/waiting after a reply: the prior report stays
  } else if (st === 'done' && rep) {
    if (!isLogic) files = entryFiles(rep);   // a step that wrote a file (a ref .md, say) shows its icon
    body = isLogic ? escapeHtml(noTitle(summaryTitle(rep.summary))) : titleOf(rep.summary);
  } else if (st === 'blocked' && blk) {
    body = titleOf(blk.summary);
  } else if (root && st !== 'dropped') {
    var take = B.threadTakeaway(task, it);   // nothing closed it yet: the latest step's takeaway
    body = take ? titleOf(take.summary) : '';
  } else if (question && st === 'done') {
    // an answered question: the REPORT's summary (above), else the person's last (plain) answer
    var ans = lastOf(b.entries.filter(function(e) { return e.action === 'HUMAN_REPLY' && !e.reject && !e.agent; }));
    body = ans ? titleOf(ans.summary) : '';
  } else if (question && commentBusy) {
    body = '';   // discussing in thread: hide the form card while the agent answers
  } else if (question && !card) {
    // an open question without a form: its goal (the title is already the headline)
    var goal = String(it.goal || '').trim();
    body = goal ? head(goal) : '';
  } else if (st === 'you' && it.question) {
    body = '<span class="msg-asks"><b>Asks:</b> ' + head(it.question) + '</span>';
  } else if (st === 'you' && rep) {
    body = titleOf(rep.summary);
  } else if (st === 'you') {
    body = escapeHtml('Waiting for a person to answer.');
  }


  var meta = [], stats = [];
  if (runs.length) {
    var secs = 0, timed = false;
    runs.forEach(function(r) {
      if (r.finished_at && r.started_at) { secs += r.finished_at - r.started_at; timed = true; }
    });
    meta.push(fmtClock(b.firstStart || runs[0].started_at || run.started_at));   // first run: where the block sits   // the row shows only the time; the rest is its hover
    // the head's numbers (blocks.js `stats`), next to the time: model · cost · duration · attempts, the order of a turn's own line
    if (run && runModelName(run)) stats.push(runModelName(run));
    // the item's cost comes from the stored fold (the total across its attempts), not summed from runs here
    if (typeof it.cost_usd === 'number' && it.cost_usd > 0) stats.push('$' + it.cost_usd.toFixed(3));
    if (timed && fmtSpan(secs)) stats.push(fmtSpan(secs));
    if (runs.length > 1) stats.push(runs.length + ' attempts');
  } else if (b.ts && (b.threadStart || (st !== 'planned' && st !== 'you'))) {
    meta.push(fmtClock(b.ts));   // no run of its own (a report written outside a run): when it said it
  }
  var bad = run && run.outcome && run.outcome !== 'ok' && st !== 'done';
  var tip = [stateTip, it.key, (it.after || []).length ? 'after ' + it.after.join(', ') : '',
    run && run.session_id ? 'session ' + run.session_id : ''].filter(Boolean).join(' · ');
  // the rail marker's glyph; its shape and colour come from the state (CSS)
  var mark = st === 'done' ? (isLogic ? '' : '✓') : { blocked: '!', you: '!', dropped: '–' }[st] || '';

  // The main timeline shows what happened, not what to do: no buttons here. An item that waits for a person
  // or is blocked has one way in, its thread link ("Reply" before anyone wrote, then "N replies"); the
  // thread's composer holds Reply, Resolve, Reject and Drop.
  var actionsModel = null;
  var needsYou = st === 'you' || st === 'blocked';
  var link = threadLink(task, it);
  if (!link && needsYou && itemActions(it, task).length) link = { key: it.key, label: '', people: [], lastTs: 0, note: '', last: null };
  if (link && needsYou && !card) link.reply = true;
  if (link && !link.label && !link.note && !link.reply) link = null;

  // Worker fields use compact chips; human answers and thread rollups keep their existing outcome icon.
  var outcome = st === 'done' && !isLogic ? (root ? threadOutcome(it) : storyOutcome(it)) : null;
  var compact = !question && !root;
  // what the card has to say: once there is a conclusion it is the main line, and the task's title steps back
  // to a light label in the head (docs/design/work-item-ui-unification.md §3.1). A question keeps its own title.
  var said = null;
  if (root) {
    var closed = st === 'done' && rep ? rep : st === 'blocked' && blk ? blk : st !== 'dropped' ? B.threadTakeaway(task, it) : null;
    said = closed && closed.summary;
  } else if (!question) {
    said = st === 'done' && rep ? rep.summary : st === 'blocked' && blk ? blk.summary : null;
  }
  var name = it.title || it.key, label = null, titleHtml = '', mainLine = name;
  var concl = said ? headline(said) : null;
  if (concl && concl.title) {
    mainLine = concl.title;
    titleHtml = prependOutcome(renderInline(concl.title), outcome);
    label = { text: name, tip: name };
    body = pointsHtml(concl.points);
  }
  var outputRows = rep && rep.form ? reportFieldRows(it, rep) : fieldRows(it);
  var fields = compact && (st === 'done' || rep) ? outputRows.filter(function(r) { return isCompactField(r.f); }) : [];
  var bodyFields = !question && (st === 'done' || rep) ? outputRows.filter(function(r) { return isBodyField(r.f); }) : [];
  if (outcome && body && !compact && !titleHtml) body = prependOutcome(body, outcome);
  var qa = question && st === 'done' ? humanAnswerParts(it, rep) : null;
  var dropDrop = question && it.state === 'dropped' ? B.personDrop(task, it.key) : null;
  var dropped = dropDrop ? { reason: String(summaryTitle(dropDrop.summary) || '').trim() } : null;
  var processing = commentBusy ? ((asker && asker.role) || 'agent') + ' replying…' : '';
  var promptRef = '';
  if (!root && !question) {
    var evs = task.events || [];
    for (var pi = evs.length - 1; pi >= 0; pi--) {
      var pe = evs[pi];
      if (pe && pe.action === 'AGENT_STARTED' && pe.item === it.key && pe.prompt_ref) { promptRef = pe.prompt_ref; break; }
    }
  }
  return { kind: 'story', model: {
    st: st, ready: isReady, staged: isStaged, result: false, res: null, logic: isLogic, hue: root ? 'var(--text-sub)' : ROLE_HUE[speaker] || 'var(--text-faint)',
    container: root ? containerSpeaker(task, it, st) : null,
    key: it.key, eid: 'item:' + it.key, tip: tip, anchors: (b.priorEntries || []).concat(b.entries).map(function(e) { return e.id || ''; }),
    running: st === 'running', mark: mark, stateTip: stateTip,
    title: mainLine, titleHtml: titleHtml, label: label,
    // a question is not an agent's work: its pill is the agent that asks, in front of the title
    role: question ? '' : speaker, model: run ? runModelName(run) : '',
    ask: question ? { name: asker.role || '', hue: asker.role && ROLE_HUE[asker.role] || 'var(--text-sub)',
      verb: st === 'done' || dropped ? 'asked' : 'asks you' } : null,
    tag: question ? '' : tag || '', bad: bad ? run.outcome : '',
    meta: meta.join(' · '), stats: stats.join(' · '), bodyHtml: qa && qa.autoSummary ? '' : body, answer: answer,
    qaAnswers: qa ? qa.answers : null, declined: !!(qa && qa.declined), dropped: dropped, processing: processing,
    actions: actionsModel,
    diff: root ? threadDiff(it) : it.git && it.git.diff_ref && ((it.git.files || []).length || it.git.added || it.git.deleted) ? {
      item: it.key, files: plural((it.git.files || []).length, 'file'), added: it.git.added || 0, deleted: it.git.deleted || 0 } : null,
    files: compact ? [] : files.map(fileModel), fields: compact ? fields : null, bodyFields: bodyFields, thread: link, outcome: outcome,
    embedded: (b.embedded || []).map(function(cb) { return renderStoryBlock(task, cb).model; }),
    asks: askRefs(b),
    card: card ? { task: task, item: it, thread: qThread } : null,
    // the hover actions: quote as context, open prompt, and copy the session's resume command
    mentionKey: isOpen(task) && !root ? it.key : '',
    acts: isLogic || needsYou ? null : {
      reply: false,   // replying happens in the thread, through its link
      prompt: promptRef,
      session: question ? asker.session : st !== 'running' ? runResumeCommand(run) : '',
    },
  } };
}

// Live card on the main timeline while a director (planner / chair) is thinking, matching running worker cards.
export function renderPlannerRunning(task, b) {
  var it = b.it || {}, run = b.run || null;
  var role = (run && run.role) || it.role || directorOf(task);
  var model = run ? runModelName(run) : '';
  var ts = (run && run.started_at) || b.ts || 0;
  var tip = ['Thinking', it.key, run && run.session_id ? 'session ' + run.session_id : ''].filter(Boolean).join(' · ');
  return { kind: 'story', model: {
    st: 'running', ready: false, staged: false, result: false, res: null, logic: false,
    hue: ROLE_HUE[role] || 'var(--text-faint)', key: it.key || role, eid: 'item:' + (it.key || role) + ':running',
    tip: tip, anchors: [], running: true, runningText: 'thinking…', mark: '', stateTip: 'Thinking',
    title: '', role: role, model: model, ask: null, tag: '', bad: '',
    meta: ts ? fmtClock(ts) : '', stats: model, bodyHtml: '', answer: null,
    qaAnswers: null, processing: '', actions: null, diff: null, files: [], thread: null, outcome: null,
    embedded: [], asks: [], card: null, acts: null,
  } };
}

// A thread root's rolled-up diff (items_view `thread_git`: its steps' changes, summed), as a story block's `diff`;
// the stat opens the task diff (no one step holds it). null when its steps changed nothing.
export function threadDiff(it) {
  var g = it && it.thread_git;
  if (!g || !(g.files || []).length) return null;
  return { item: '', files: plural(g.files.length, 'file'), added: g.added || 0, deleted: g.deleted || 0 };
}

// A done thread root's outcome icon: the result of its latest-reported done step (items_view `thread_verdict`,
// from the field `thread_verdict_field` describes)
export function threadOutcome(it) {
  var v = it && it.thread_verdict;
  if (v === undefined || v === null || v === '') return null;
  var f = it.thread_verdict_field || LEGACY_RESULT_FIELD, s = formShowVal(v), tone = formTone(f, s);
  return tone ? { k: f.name, v: s, tone: tone, icon: OUTCOME_ICON[tone] || '' } : null;
}

// ---- The Result card (docs/design/step-outputs-and-diff.md, Result card) -------------------------
// One commit-style card for every closed task (renderResultCard), whatever closed it: header (RESULT, status chips, time), summary (the why),
// one compact footer (diff stat + Review changes, file links). Its numbers come from the Changes total (/api/diff, fetched for
// the task in view) or, while that loads, from the steps' git summaries: /api/state runs no git.

// The task's artifacts: the handoff docs and item diffs of every item (the open item's first).
export function taskArtifacts(task, openKey) {
  var out = [], seen = {};
  workItemsOf(task).slice().sort(function(a, b) { return (b.key === openKey) - (a.key === openKey); }).forEach(function(it) {
    threadArtifacts(it, itemThread(task, it.key)).forEach(function(a) { if (!a.diff && !seen[a.path]) { seen[a.path] = 1; out.push(a); } });
  });
  return out;
}

var GIT_STATE = { active: 'unmerged', merged: 'merged', removed: 'not merged', absent: '' };

// The task's change at task scope: { files: [{ path, status, added, deleted }], added, deleted, branch, base,
// state, dirty, uncommitted, ahead, head, commit, loading }. total: the Changes tab's task total (when source != 'none'),
// else the steps' summaries (with live git flags attached when total carried them).
export function resultDiff(task, total) {
  var hasTotal = !!(total && !total.error);
  var dirty = hasTotal ? !!total.dirty : false;
  var uncommitted = hasTotal ? (total.uncommitted || 0) : 0;
  var ahead = hasTotal ? (total.ahead || 0) : 0;
  var head = (hasTotal && total.head) || '';
  var live = hasTotal && total.source === 'worktree';  // a second round: the live diff beats an old merge record
  // total.base is the main checkout's current branch: unless a live diff, a merge says where it went
  var recorded = (task.merge && task.merge.base) || '';
  var base = (!live && recorded) || (hasTotal && total.base) || recorded || 'main';
  var mergedCommit = live ? '' : (task.merge && task.merge.commit) || (hasTotal && total.source === 'commit' && total.commit) || '';
  if (hasTotal && Array.isArray(total.files) && (!total.source || total.source !== 'none')) {
    var files = total.files.map(function(f) {
      return { path: f.path, status: f.binary ? 'binary' : f.status || 'modified', added: f.added || 0, deleted: f.deleted || 0 };
    });
    return { files: files, added: total.added || 0, deleted: total.deleted || 0, branch: total.branch || '', base: base,
      state: total.source === 'commit' ? 'merged' : live ? 'unmerged' : GIT_STATE[total.state] || '',
      dirty: dirty, uncommitted: uncommitted, ahead: ahead, head: head, commit: mergedCommit, loading: false };
  }
  // Step diffs are cumulative on a worktree: take the latest non-director step with files, never a sum.
  var by = {}, order = [], pick = null, DIR = null;
  (task.items || []).forEach(function(it) {
    if (isDirector(it.role, task) || !(it.git && it.git.diff_ref && (it.git.files || []).length)) return;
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
    branch: (task.merge && task.merge.branch) || (hasTotal && total.branch) || (task.worktree ? 'blast/' + task.id : ''), base: base,
    state: task.merge && !live ? 'merged' : (hasTotal ? GIT_STATE[total.state] || '' : ''),
    dirty: dirty, uncommitted: uncommitted, ahead: ahead, head: head, commit: mergedCommit, loading: !hasTotal };
}

// The item's core result: { f, v } or null
function coreResult(it) {
  var row = resultRows(it).find(function(r) { return r.rank === 0; });
  var v = row ? String(row.value).trim() : '';
  return v ? { f: row.f, v: v } : null;
}

// The latest reviewer's verdict: { label: 'review: pass', cls } or null
// A result that is the verdict of its role: the core field is the one the fleet names for the role
function isVerdict(it, res, task) { return !!res && res.f.name === verdictField(it.role, task); }

function reviewChip(task) {
  // by when each verdict was reported: a review item reruns under one key, so item order is not report order
  var at = {};
  (task.entries || []).forEach(function(e) { if (e.action === 'REPORT') at[e.item] = e.seq || 0; });
  var rv = workItemsOf(task).filter(function(it) { return it.state === 'done' && isVerdict(it, coreResult(it), task); })
    .sort(function(a, b) { return (at[a.key] || 0) - (at[b.key] || 0); }).pop();
  if (!rv) return null;
  var res = coreResult(rv), tone = formTone(res.f, res.v);
  return { kind: 'review', label: 'review: ' + res.v, cls: tone ? 'is-' + tone : '', tip: rv.title || rv.key };
}

// The parts around the Result's summary. own: the closing record's files (its handoff); status: how it closed.
// { changes: { added, deleted, files, branch, state, loading } | null, chips: [...], files: [fileModel] }
// chips sit in the header (review verdict, merged <sha> / unmerged, a non-resolved status); changes and files
// make the one footer row. With a diff: the closing handoff plus the docs the steps wrote outside it; without
// one: the closing handoff plus the task's document artifacts, deduped.
export function resultParts(task, total, own, status) {
  var d = resultDiff(task, total), n = d.files.length;
  var arts = taskArtifacts(task);
  var changed = {};
  d.files.forEach(function(f) { changed[f.path] = 1; });
  var seen = {}, files = [];
  var add = function(p) { if (p && !seen[p]) { seen[p] = 1; files.push(fileModel({ path: p })); } };
  (own || []).forEach(function(f) { add(f.path); });
  arts.forEach(function(a) {
    if (n && (changed[a.path] || /^refs\//.test(a.path))) return;
    add(a.path);
  });
  var chips = [];
  var rv = reviewChip(task);
  if (rv) chips.push(rv);
  var commit = d.state === 'merged' ? d.commit || (total && total.commit) || '' : '';
  if (commit) chips.push({ kind: 'merge', label: 'merged', sha: String(commit).slice(0, 7), tip: String(commit), cls: 'is-merge' });
  else if (n && d.state === 'unmerged') chips.push({ kind: 'unmerged', label: 'unmerged', cls: 'is-warn' });
  if (status && status !== 'RESOLVED') chips.push({ kind: 'status', label: statusLabel(status).toLowerCase(), cls: 'is-warn' });
  return {
    changes: n ? { added: d.added, deleted: d.deleted, files: plural(n, 'file'), branch: d.branch, state: d.state, loading: d.loading } : null,
    chips: chips, files: files,
  };
}

// A summary's points as a list ('' for none): the headline is drawn as the card's title
function pointsHtml(pts) {
  return pts.length ? renderRich(pts.map(function(p) { return p.charAt(0) === '>' ? p : '- ' + p; }).join('\n')) : '';
}
// Structured person-filled answers (or declined status) on a settled `role: human` card, plus whether `rep.summary` was auto-built.
export function humanAnswerParts(it, rep) {
  if (!it || it.role !== 'human') return null;
  if (it.declined || (rep && rep.declined)) {
    var decTitle = rep ? String(summaryTitle(rep.summary) || '').trim() : String(it.result || '').trim();
    var autoDec = !decTitle || /^declined(\s+to\s+answer)?\.?$/i.test(decTitle);
    return { answers: [], declined: true, autoSummary: autoDec };
  }
  if (!it.form || !it.form.values) return null;
  var vals = it.form.values, fields = it.form.fields || [], byName = {};
  fields.forEach(function(f) { byName[f.name] = f; });
  var answers = [];
  fields.forEach(function(f) {
    if (f.fill !== 'person') return;
    var v = vals[f.name];
    if (isEmpty(v)) return;
    answers.push({ name: f.name, label: f.label || f.name, value: formShowVal(v), ...(isFileValue(v) ? { file: v } : {}) });
  });
  if (!answers.length) return null;
  var rawTitle = rep ? String(summaryTitle(rep.summary) || '').trim() : '';
  var firstAuto = answers[0].name + ': ' + answers[0].value;
  var autoSingle = rawTitle === firstAuto || (answers.length === 1 && rawTitle === answers[0].value);
  var autoJoined = answers.map(function(a) { return a.name + ': ' + a.value; }).join(' · ');
  var autoLegacy = answers.map(function(a) { return a.name + ': ' + a.value; }).join('; ');
  var autoSummary = !rawTitle || autoSingle || rawTitle === autoJoined || rawTitle === autoLegacy;
  return { answers: answers, autoSummary: autoSummary };
}

// Whether the changes card shows: a drained task waiting on the person (not closed); else, while nothing runs,
// a live worktree (dirty or unmerged commits, with files: a closed or merged task edited again, a paused task),
// or without one the merge / commit the task ended in (kept for good, closed or not).
export function showChangesCard(task, total) {
  if (!task) return false;
  if (task.run !== 'closed' && task.drained_waiting) return true;
  if (task.active_run) return false;
  var items = Array.isArray(task.items) ? task.items : [];
  if (items.some(function(it) { return it && it.state === 'running'; })) return false;
  if (total && total.source === 'worktree') {
    return Array.isArray(total.files) && !!total.files.length && (!!total.dirty || (total.ahead || 0) > 0);
  }
  return !!resultDiff(task, total).commit;
}

// The message the UI's Close sends the planner; its title also marks the request on the board (closePending).
export var CLOSE_REQUEST = {
  title: 'Close this task as RESOLVED',
  points: ['Summarize the whole task end to end, every step and not only the last one, as blast:close-summary says, then close it.',
    'Do not add items, and do not commit or merge.',
    'If the task cannot be closed, say why instead of closing it.'],
};

// How Close closes an open task: the director's role name (it writes the whole-task summary and closes) only when a turn of it
// can run now; else 'direct' (a message would put a director: none task back on duty, a paused one refuses it,
// a spent budget never runs it, a flow task or a server without a scheduler has nobody to answer).
export function closeMode(task) {
  var cap = task.max_cost_usd;
  var spent = cap != null && planCost(task) >= Number(cap);
  return task.close_mode !== 'direct' && task.run === 'running' && task.director !== 'none' && !task.held && !task.flow && !!task.scheduler && !spent
    ? directorOf(task) : 'direct';
}

// The POST a Close makes; ``direct`` forces the plain close (Close without summary, always so in 'direct' mode).
export function closeRequest(task, project, direct) {
  if (!direct && closeMode(task) !== 'direct') {
    return { mode: closeMode(task), url: '/api/tasks/message', body: { project: project, task: task.id, text: CLOSE_REQUEST, author: 'human' } };
  }
  return { mode: 'direct', url: '/api/tasks/resolve',
    body: { project: project, task: task.id, outcome: 'RESOLVED', summary: 'Closed from the dashboard', author: 'human' } };
}

// Whether the planner still owes the close a person asked for: their latest message to it is the close request,
// it has not reported or blocked since, and nothing waits on the person.
export function closePending(task) {
  if (!task || closeMode(task) === 'direct') return false;
  if (itemsOf(task).some(function(it) { return it.waits_for; })) return false;
  var director = directorOf(task);
  var mine = entriesOf(task).filter(function(e) { return e.item === director; });
  var asked = mine.filter(function(e) { return e.action === 'HUMAN_REPLY'; }).pop();
  if (!asked || summaryTitle(asked.summary) !== CLOSE_REQUEST.title) return false;
  return !mine.slice(mine.indexOf(asked) + 1).some(function(e) { return e.action === 'REPORT' || e.action === 'BLOCKED'; });
}

// Model for the Review / Commit / Merge / Close card when a task is drained and waiting on the person.
export function changesCardModel(task, total) {
  var d = resultDiff(task, total);
  var n = d.files.length;
  var rv = reviewChip(task);
  var isMerged = d.state === 'merged' || !!d.commit;
  var wt = !!task.worktree;
  var defaultMsg = (taskLabel(task) || task.id || 'task') + ': ' + (task.title || 'changes');
  var tone = 'ready', headline = 'All steps finished', subtitle = '', canCommit = false, canMerge = false;
  if (isMerged) {
    tone = 'merged';
    headline = 'Merged into ' + (d.base || 'main');
    subtitle = (d.branch ? d.branch + ' · ' : '') + (d.commit ? String(d.commit).slice(0, 7) : '');
  } else if (wt && d.dirty) {
    tone = 'attention';
    headline = 'Uncommitted changes · ready to merge';
    subtitle = plural(d.uncommitted || n || 1, 'uncommitted file') + (d.branch ? ' on ' + d.branch + ' → ' + (d.base || 'main') : '');
    canCommit = true;
    canMerge = true;
  } else if (wt && (d.ahead > 0 || n > 0 || d.loading)) {
    tone = 'attention';
    headline = 'Ready to merge';
    subtitle = (d.ahead ? plural(d.ahead, 'commit') + ' on ' : '') + (d.branch || 'blast/' + task.id) + ' → ' + (d.base || 'main');
    canMerge = true;
  } else if (!wt && d.dirty) {
    tone = 'attention';
    headline = 'Uncommitted changes';
    subtitle = plural(d.uncommitted || n || 1, 'uncommitted file') + (d.branch ? ' on ' + d.branch : '');
    canCommit = true;
  } else if (n > 0) {
    tone = 'ready';
    headline = 'All changes committed';
    subtitle = [d.branch, d.head ? String(d.head).slice(0, 7) : ''].filter(Boolean).join(' · ');
  } else {
    subtitle = 'Ready to close or message ' + directorOf(task) + ' for the next step';
  }
  var primaryAct = canMerge ? 'merge' : canCommit ? 'commit' : 'close';
  return {
    taskId: task.id, worktree: wt, tone: tone, headline: headline, subtitle: subtitle,
    filesCount: n ? plural(n, 'file') : '', files: d.files, added: d.added, deleted: d.deleted,
    branch: d.branch || (wt ? 'blast/' + task.id : ''), base: d.base || 'main',
    dirty: !!d.dirty, uncommitted: d.uncommitted || 0, ahead: d.ahead || 0,
    head: d.head || '', commit: d.commit || '', merged: isMerged, loading: !!d.loading,
    review: rv, defaultMessage: defaultMsg, closeMode: closeMode(task),
    canReview: n > 0, canCommit: canCommit, canMerge: canMerge, primaryAct: primaryAct,
  };
}
// The one Result card of a closed task, whatever closed it (data: storyItems(task).closing, board.js):
// { key, out: the stream block }, null while the task is open. total: the Changes total (null while it loads).
export function renderResultCard(task, story, total) {
  var c = story.closing;
  if (!c) return null;
  var rep = c.report, res = c.resolve, b = c.block;
  var status = (res && res.outcome) || task.outcome || 'RESOLVED';
  var said = rep ? rep.summary : res && !B.isGenericClose(res.summary) ? res.summary : null;
  var from = rep || res || {};
  var head = cleanLead(summaryTitle(said));
  var parts = resultParts(task, total, entryFiles(from), status);
  if (!said && status === 'RESOLVED') parts.chips.push({ kind: 'status', label: statusLabel(status).toLowerCase(), cls: 'is-pass' });
  var stamp = (res || from).timestamp;
  var it = rep && rep.item ? itemByKey(task, rep.item) : null;
  var fields = !it ? [] : (rep.form ? reportFieldRows(it, rep) : fieldRows(it)).filter(function(r) { return isBodyField(r.f); });
  // a card that takes a block's place keeps its anchors, its thread and what hangs on it
  var key = b ? 'item:' + b.it.key : 'result:' + (from.id || task.id);
  var model = {
    st: 'done', ready: false, result: true, logic: false, hue: 'var(--accent-green)',
    key: (it && it.key) || '', eid: b ? key : from.id || '',
    tip: 'Result · ' + statusLabel(status) + (from.author ? ' · ' + from.author : ''),
    anchors: b ? (b.priorEntries || []).concat(b.entries).map(function(e) { return e.id || ''; }) : [from.id || ''],
    running: false, mark: '✓', stateTip: 'Result', title: head || 'Result', role: '', model: '',
    ask: null, tag: head ? 'result' : '', bad: '', meta: stamp ? fmtClock(stamp) : '', metaTip: from.author || '',
    bodyHtml: head ? pointsHtml(summaryPoints(said)) : '', bodyFields: fields, answer: null, actions: null, diff: null, files: [], thread: null,
    embedded: b ? (b.embedded || []).map(function(cb) { return renderStoryBlock(task, cb).model; }) : [],
    asks: b ? askRefs(b) : [], card: null, acts: null, res: parts,
  };
  return { key: key, out: { kind: 'story', model: model } };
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

export function messages(n) { return n + (n === 1 ? ' message' : ' messages'); }

// The line under an item once its thread has activity — replies, comments, or yielded child items
// (Gmail's count: nothing besides the output, no link): "3 messages · you, explorer", plus live status when queued or working.
// Counts are cached on the task object (a refresh brings new objects). null: nothing in thread yet.
// { key, label, people: [{ name, hue, person }], lastTs, note }
export function threadLink(task, it) {
  if (!task._threadCounts) task._threadCounts = threadCounts(task);
  var c = task._threadCounts[it.key];
  if (!c) return null;
  var note = c.thread ? ''   // a root's replies wait for the agent's comment turn, not for a run of the item
    : c.queued ? replies(c.queued) + ' queued · runs after this turn'
    : c.pending && it.role !== 'human' && (it.state === 'ready' || it.state === 'waiting') ? 'reply waiting for its turn'
    : c.childRunning ? c.childRunning + ' working…' : '';
  if (!c.count && !note) return null;
  var seenPpl = {}, people = [];
  var addPerson = function(name, hue, person) {
    if (!name || seenPpl[name]) return;
    seenPpl[name] = 1;
    people.push({ name: name, hue: hue, person: person });
  };
  c.people.forEach(function(a) { addPerson(/^human$/i.test(a) ? 'you' : a, 'var(--person)', true); });
  if (c.answers) addPerson(it.role || 'agent', ROLE_HUE[it.role] || 'var(--text-sub)', false);
  (c.children || []).forEach(function(ch) {
    if (ch.role === 'human') addPerson('you', 'var(--person)', true);
    else addPerson(ch.role || 'agent', ROLE_HUE[ch.role] || 'var(--text-sub)', false);
  });
  // the item's settled output is one of the thread's messages: its author is a participant too
  if (c.outputInThread && c.outputAuthor) {
    if (/^human$/i.test(c.outputAuthor) || it.role === 'human') addPerson(/^human$/i.test(c.outputAuthor) ? 'you' : c.outputAuthor, 'var(--person)', true);
    else addPerson(c.outputAuthor, ROLE_HUE[c.outputAuthor] || 'var(--text-sub)', false);
  }
  var q = it.role === 'human';
  return { key: it.key, label: c.count ? messages(c.count) : '', people: people, lastTs: c.lastTs, note: note,
    last: (q || c.thread) && c.count && c.last && c.last.text ? { who: c.last.person ? (/^human$/i.test(c.last.author) ? 'you' : c.last.author) : c.last.author, text: c.last.text } : null };
}

export function itemActionsModel(task, it) {
  var acts = itemActions(it, task);
  if (!acts.length) return null;
  var label = { reply: 'Reply', resolve: resolveKind(it).label, reject: 'Reject', approve: 'Approve', retry: 'Retry', drop: 'Drop' };
  return {
    taskId: task.id || '', key: it.key, id: (task.id || '') + ':' + it.key, input: false, human: it.role === 'human', waitsFor: it.waits_for || null,
    hint: it.waits_for ? 'Reply to the agent…' : 'Reply to clear the block (needed to drop: the reason)…',
    buttons: acts.map(function(a) { return { act: a, label: label[a], title: a === 'resolve' ? resolveKind(it).title : '' }; }),
  };
}

// DROP: harness bookkeeping, one faint line
export function renderQuietRow(task, e) {
  var what;
  if (e.action === 'DROP') {
    what = 'dropped ' + (e.keys || []).map(function(k) { var i = itemByKey(task, k); return '<b>' + escapeHtml(i ? i.title || k : k) + '</b>'; }).join(', ');
  }
  var reason = summaryText(e.summary);
  return eventRow({
    cls: 'is-quiet', eid: e.id, title: (e.id || '') + (e.timestamp ? ' · ' + fmtFull(e.timestamp) : ''),
    icon: ICON_PLUS, label: escapeHtml(e.author || 'blast') + ' ' + what + (reason ? ' ·' : ''),
    headHtml: escapeHtml(splitSummary(reason).head), expandable: false,
  });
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
  else if (isOpen(task) && task.run === 'draft') parts.push('not started');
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
  var actionData = entry.data;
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

  var text = cleanLead(summaryText(entry.summary));
  return { kind: 'msg', model: {
    eid: eid, copyId: true, cont: !!cont, foldMeta: foldMeta, author: author, speaker: speakerModel(entry), kind: kind,
    // a person's words have no model
    stats: speakerModel(entry).person ? '' : opts.model || '', time: fmtClock(entry.timestamp), timeTitle: fmtFull(entry.timestamp),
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

// Task updates (budget, tags, reopening): one line each
export function renderEventRow(entry) {
  var who = '<b>' + escapeHtml(entry.author || 'blast') + '</b>';
  var label = '', icon = ICON_PLUS, text = (entry.reason || '').trim();
  if (entry.action === 'TASK_UPDATED') {
    var what = changeText(entry);
    if ((entry.changes || {}).merge && /^merged as [0-9a-f]+$/i.test(text)) {  // the label already names the commit
      what = what.replace(/(^| · )merge /, '$1merged ').replace(/^merged /, 'merged ');
      text = '';
      label = who + ' ' + escapeHtml(what);
    }
    if (!label) label = who + ' set ' + escapeHtml(what);
    if (/^Budget extended by \d+ turn/i.test(text)) text = '';  // the default text repeats the label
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
  if (!isOpen(task)) return '';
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

