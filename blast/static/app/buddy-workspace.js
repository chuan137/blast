// Task Buddy Workspace (docs/design/buddy-ui.md §3): what sits on top of a task (the running agents, the open
// to-dos and questions), the Buddy turns that run through the stream, and the one dock under it. Everything
// here goes through the Phase 1/2 APIs; the Buddy thread is the server's, only what is in flight lives here.
import { Fragment } from 'preact';
import { useState } from 'preact/hooks';
import { html } from './html.js';
import { Message } from './blocks.js';
import { Composer } from './composer.js';
import { HumanCard } from './question-card.js';
import { drafts, expand } from './store.js';
import { useTick } from './hooks.js';
import { activePlanRuns, itemByKey, itemsOf, timelineOf } from './lib/board.js';
import { fmtClock, fmtFull } from './lib/format.js';
import { renderRich, summaryTitle } from './lib/text.js';
import { buddyConversation } from './lib/conv.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');
const raw = (markup) => ({ __html: markup });
const post = (url, body) => fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  .then((r) => r.json().catch(() => ({})).then((b) => ({ ok: r.ok, b })));

// ---- The thread of the task on screen -------------------------------------------------------------

export const buddy = { key: null, turns: [], running: null, pending: [], error: '' };
let gen = 0, asked = 0;   // gen: which visit of a task an answer belongs to; asked: ids of pending questions

// Read the task's turns; `redraw` is called when they changed
export function loadBuddy(project, task, redraw) {
  const key = project + '/' + task;
  if (buddy.key !== key) { gen += 1; Object.assign(buddy, { key, turns: [], running: null, pending: [], error: '' }); }
  const visit = gen;
  return fetch('/api/tasks/buddy?project=' + encodeURIComponent(project) + '&task=' + encodeURIComponent(task))
    .then((r) => r.json()).then((b) => {
      if (visit !== gen) return;
      const turns = b.turns || [], running = b.running || null;
      const changed = running !== buddy.running || JSON.stringify(turns) !== JSON.stringify(buddy.turns);
      Object.assign(buddy, { turns, running });
      if (changed) redraw();
    }).catch(() => {});
}

// A question to Buddy: shown as pending at once; a failed one goes back into the box
export function askBuddy({ project, task, question, target, redraw }) {
  const visit = gen, mine = { id: ++asked, question };
  buddy.pending = buddy.pending.concat([mine]);
  buddy.error = '';
  redraw();
  const failed = (why) => ({ ok: false, b: { error: why } });
  return post('/api/tasks/buddy', { project, task, question, target }).catch((e) => failed(String(e.message || e))).then((r) => {
    if (visit !== gen) return false;   // the reader moved to another task
    buddy.pending = buddy.pending.filter((p) => p !== mine);
    if (r.ok && r.b.answer !== undefined) {
      if (!buddy.turns.some((t) => t.id === r.b.id)) buddy.turns = buddy.turns.concat([Object.assign({ kind: 'chat' }, r.b)]);
    } else {
      buddy.error = r.b.error || 'Failed';
      const key = 'buddy:' + task;
      if (!drafts.peek(key)) drafts.set(key, question);
    }
    redraw();
    return r.ok;
  });
}

// What the dock's quoted tags make the question about: the first one, else the task
export function targetOf(contexts) {
  const c = (contexts || [])[0];
  if (!c) return { kind: 'task' };
  return c.path ? { kind: 'diff', path: c.path } : { kind: 'item', item: c.key };
}

// ---- Turns in the stream --------------------------------------------------------------------------

const BUDDY = { name: 'Buddy', hue: 'var(--accent-purple)', title: 'Buddy' };
const KIND_LABELS = { digest: '总结', inspect: '巡检', doc_sync: '文档维护' };
const YOU = { person: true, name: 'You', title: 'You' };
const rich = (s) => html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(renderRich(String(s || '')))}></div>`;

// What a proposal's button does: [label, label once used, the call]
const PROPOSALS = {
  dispatch: ['▶ 派工执行', '✓ 已派工', (p, ctx) => ctx.dispatch(p.message, p.refs)],
  todos: ['+ 加入待办清单', '✓ 已加入待办', (p, ctx) => ctx.addTodos(p.title, p.items)],
  task: ['+ 新建任务', '✓ 已新建任务', (p, ctx) => ctx.declareTask(p)],
};

// A proposal's button: dispatch it to the planner, put its to-dos on the board, or declare a task. Used once;
// `onDone` runs after it succeeded.
function Proposal({ p, id, ctx, onDone }) {
  const [busy, setBusy] = useState(false);
  const done = expand.get(id) === true;
  const dispatch = p.type === 'dispatch';
  const [label, used, call] = PROPOSALS[p.type];
  const run = async () => {
    setBusy(true);
    try {
      if (await call(p, ctx)) { expand.set(id, true); if (onDone) await onDone(); }
    } finally { setBusy(false); }
  };
  const detail = dispatch ? p.message : p.type === 'task' ? p.goal : p.items.map((i) => i.text).join('\n');
  return html`<div class="bd-proposal">
    <button type="button" class="cmp-btn" data-act=${p.type} disabled=${busy || done || (dispatch && !ctx.canDispatch)}
      title=${detail} onClick=${run}>${done ? used : label}</button>
    <span class="bd-proposal-l">${dispatch ? p.label : p.title}</span></div>`;
}

// A turn's finding; "已知晓" while it is open (`open`)
function Finding({ finding, open, onDismiss }) {
  const [busy, setBusy] = useState(false);
  const dismiss = async () => {
    setBusy(true);
    try { await onDismiss(); } finally { setBusy(false); }
  };
  return html`<div class=${cx('bd-finding', 'is-' + finding.severity, !open && 'is-settled')} data-finding=${finding.severity}>
    <span class="bd-finding-t">${finding.title}</span>
    ${open ? html`<button type="button" class="cmp-btn is-ghost" data-act="dismiss" disabled=${busy} onClick=${dismiss}>✓ 已知晓</button>` : null}
  </div>`;
}

// One turn of the thread (model: {turn, key, task, open, closed}): a question and its answer, or a background turn.
// The cards are direct children of the stream.
export function BuddyTurn({ model, ctx }) {
  const t = model.turn;
  const when = t.ts ? { time: fmtClock(t.ts), timeTitle: fmtFull(t.ts) } : {};
  // a closed task takes no instruction or to-do any more
  const proposals = (t.proposals || []).filter((p) => PROPOSALS[p.type] && (!model.closed || p.type === 'task'));
  const edits = t.doc_edits || [];
  const dismiss = () => ctx.dismissFinding(t.id, model.task);
  const attach = t.finding || edits.length || proposals.length ? html`
    ${t.finding ? html`<${Finding} finding=${t.finding} open=${model.open} onDismiss=${dismiss} />` : null}
    ${edits.length ? html`<div class="bd-docs">${edits.map((f) => html`<span key=${f.path} class="msg-chip" data-doc=${f.path}
      title=${f.status}>${f.path} +${f.added || 0} −${f.deleted || 0}</span>`)}</div>` : null}
    ${proposals.length ? html`<div class="bd-proposals">${proposals.map((p, i) => html`<${Proposal} key=${i} p=${p}
      id=${'buddy-done:' + model.key + ':' + i} ctx=${ctx} onDone=${model.open ? dismiss : null} />`)}</div>` : null}` : null;
  const answer = { speaker: BUDDY, eid: 'buddy:' + model.key, cls: cx('is-buddy', 'is-' + t.kind), ...when,
    chips: KIND_LABELS[t.kind] ? [{ label: KIND_LABELS[t.kind] }] : [],
    body: rich(t.answer), attach, attrs: { 'data-turn-kind': t.kind } };
  if (t.kind !== 'chat') return html`<${Message} ctx=${ctx} model=${answer} />`;
  // a question and its answer are one conversation
  return html`<div class="conv-box" data-conv-state=${buddyConversation(model.task, t).st}>
    <${Message} ctx=${ctx} model=${{ speaker: YOU, eid: 'buddy-q:' + model.key, cls: 'is-buddy', ...when, body: rich(t.question) }} />
    <${Message} ctx=${ctx} model=${answer} />
  </div>`;
}

// The stream blocks of the thread, oldest first: [{ key, ts, kind: 'buddy', model }].
// `state` is the task as /api/state has it: its open findings, and whether it is closed.
export function buddyBlocks(task, state) {
  const open = new Set(((state && state.buddy_findings) || []).map((f) => f.turn_id));
  const closed = !!state && state.run === 'closed';
  return buddy.turns.map((t) => {
    const c = buddyConversation(task, t);
    return { key: c.id, ts: c.ts, kind: 'buddy', model: { turn: t, key: c.key, task, open: open.has(t.id), closed } };
  });
}

// What is in flight, at the end of the stream
export function BuddyPending({ model }) {
  return html`<div class="bd-pending">
    ${model.pending.map((p) => html`<div key=${p.id} class="bd-wait"><span class="bd-q">${p.question}</span> <span class="msg-muted">Buddy is thinking…</span></div>`)}
    ${model.running === 'digest' ? html`<div class="bd-wait msg-muted">Buddy is working…</div>` : null}
    ${model.error ? html`<div class="bd-wait qc-err">${model.error}</div>` : null}
  </div>`;
}

// ---- Pinned on top --------------------------------------------------------------------------------

// What each running agent is at, from the board alone (no model call)
export function liveRows(task, now) {
  const files = (task.changed_files || []).length;
  return activePlanRuns(task).map(({ run }) => {
    const it = run.item ? itemByKey(task, run.item) : null;
    const notes = timelineOf(task).filter((e) => e.action === 'PROGRESS' && e.item === run.item && (e.timestamp || 0) >= (run.started_at || 0));
    const last = notes[notes.length - 1];
    return { key: (run.item || '') + ':' + (run.started_at || 0), role: run.role || run.author || 'agent',
      title: (it && it.title) || run.item || '', steps: notes.length, note: last ? summaryTitle(last.summary) : '',
      secs: run.started_at ? Math.max(0, Math.floor(now - run.started_at)) : null, files };
  });
}

function BuddyLiveStrip({ task }) {
  useTick(1000);
  const rows = liveRows(task, Date.now() / 1000);
  return rows.map((r) => html`<div key=${r.key} class="bd-live" data-live=${r.role}>⚡ <b>${r.role}</b>${r.title ? ' · ' + r.title : ''}
    ${r.steps ? ' · ' + r.steps + ' steps' : ''}${r.secs !== null ? ' · ' + (r.secs >= 60 ? Math.floor(r.secs / 60) + 'm' : r.secs + 's') : ''}
    ${r.files ? ' · ' + r.files + (r.files === 1 ? ' file' : ' files') : ''}${r.note ? html`<span class="bd-note"> — ${r.note}</span>` : null}</div>`);
}

// The one-line input that adds a to-do to the task (ctx.addTodos)
export function QuickTodo({ ctx }) {
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const add = async (e) => {
    e.preventDefault();
    if (!text.trim() || busy) return;
    setBusy(true);
    try { if (await ctx.addTodos('', [{ text: text.trim() }])) setText(''); } finally { setBusy(false); }
  };
  return html`<form class="bd-add" onSubmit=${add}>
    <input class="qc-in" type="text" name="todo" value=${text} placeholder="新增待办…" disabled=${busy} onInput=${(e) => setText(e.target.value)} />
    <button type="submit" class="cmp-btn" disabled=${busy || !text.trim()}>+ 新增待办</button></form>`;
}

// The open items that wait on a person
export const pinnedItems = (task) => task.run === 'closed' ? [] : itemsOf(task).filter((i) => i.role === 'human' && i.form && i.waits_for);

// Props: { task, threadOf(key), filter, onFilter, ctx }; draws nothing when there is nothing to pin
export function BuddyPinned({ task, threadOf, filter, onFilter, ctx }) {
  const items = pinnedItems(task);
  const running = activePlanRuns(task).length > 0;
  const talked = buddy.turns.length > 0 || buddy.pending.length > 0;
  if (!items.length && !running && !talked) return null;
  return html`<div class="bd-top">
    <${BuddyLiveStrip} task=${task} />
    ${items.length ? html`<div class="bd-todos" data-pinned>
      <${QuickTodo} ctx=${ctx} />
      ${items.map((i) => html`<div key=${i.key} class="bd-todo-card" data-pinned-item=${i.key}>
        <div class="bd-todo-t">${i.title || i.key}</div>
        <${HumanCard} task=${task} item=${i} thread=${threadOf(i.key)} ctx=${ctx} hideGoal=${true} /></div>`)}
    </div>` : null}
    ${talked ? html`<div class="bd-filter" role="group" aria-label="Filter the stream">${[['all', 'All'], ['buddy', 'Buddy']].map(([v, label]) => html`
      <button type="button" key=${v} data-filter=${v} class=${cx(filter === v && 'is-active')} aria-pressed=${String(filter === v)} onClick=${() => onFilter(v)}>${label}</button>`)}</div>` : null}
  </div>`;
}

// ---- The dock -------------------------------------------------------------------------------------

// The one box under the main thread. Enter asks Buddy, whatever the task is doing; `dispatch` is the
// planner's model (lib/thread.js taskDockModel), null for a task without one.
// Props: { model, draftKey, candidates, onPickQuote, onAsk(text), onDispatch(act, text), onDrive(change), ctx }
export function BuddyDock({ model, onAsk, onDispatch, onDrive, ctx, ...composer }) {
  const [adding, setAdding] = useState(false);
  const [checking, setChecking] = useState('');   // the task (its draft key) whose check is in flight
  const check = async () => {
    setChecking(composer.draftKey);
    try { await ctx.checkBuddy(); } finally { setChecking(''); }
  };
  const send = model && model.input ? [{ act: 'fresh', label: 'Start fresh', kind: 'ghost', title: 'Message the planner in a new session' },
    { act: 'send', label: '▶ 直接派工', kind: '', title: 'Send to the planner' }] : [];
  const trail = html`${model ? model.drive.map((d) => html`<button type="button" key=${d.act} data-act=${d.act} class="cmp-btn is-ghost"
    onClick=${() => onDrive(d.change)}>${d.label}</button>`) : null}`;
  const lead = html`<button type="button" class="cmp-trig" data-act="add-todo" aria-expanded=${String(adding)} onClick=${() => setAdding(!adding)}>+ 待办</button>
    <button type="button" class="cmp-trig" data-act="check" title="让 Buddy 现在巡检这个任务" disabled=${checking === composer.draftKey} onClick=${check}>巡检</button>`;
  return html`${adding ? html`<${QuickTodo} ctx=${ctx} />` : null}
    <${Composer} ...${composer} lead=${lead} trail=${trail} status=${model && model.status ? { tone: 'dock', text: model.status } : null}
      placeholder="问 Buddy…（随时可问；@item 引用步骤）"
      buttons=${send.concat([{ act: 'ask', label: 'Ask Buddy', kind: 'primary' }])}
      onAction=${(act, text) => (act === 'ask' ? onAsk(text) : onDispatch(act, text))} />`;
}
