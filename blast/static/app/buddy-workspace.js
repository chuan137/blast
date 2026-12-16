// Buddy turns in the main thread and its composer.
import { useState } from 'preact/hooks';
import { html } from './html.js';
import { Message } from './blocks.js';
import { Composer } from './composer.js';
import { contexts, drafts, expand, notes } from './store.js';
import { fmtClock, fmtFull } from './lib/format.js';
import { renderRich } from './lib/text.js';
import { buddyConversation } from './lib/models.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');
const raw = (markup) => ({ __html: markup });
const post = (url, body) => fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  .then((r) => r.json().catch(() => ({})).then((b) => ({ ok: r.ok, b })));

// ---- The thread of the task on screen -------------------------------------------------------------

export const buddy = { key: null, turns: [], pending: [], error: '' };
let gen = 0, asked = 0;   // gen: which visit of a task an answer belongs to; asked: ids of pending questions

// Read the task's turns; `redraw` is called when they changed
export function loadBuddy(project, task, redraw) {
  const key = project + '/' + task;
  if (buddy.key !== key) { gen += 1; Object.assign(buddy, { key, turns: [], pending: [], error: '' }); }
  const visit = gen;
  return fetch('/api/tasks/buddy?project=' + encodeURIComponent(project) + '&task=' + encodeURIComponent(task))
    .then((r) => r.json()).then((b) => {
      if (visit !== gen) return;
      const turns = (b.turns || []).filter(t => t.kind === 'chat');
      const changed = JSON.stringify(turns) !== JSON.stringify(buddy.turns);
      buddy.turns = turns;
      if (changed) redraw();
    }).catch(() => {});
}

// A question to Buddy: shown as pending at once; a failed one goes back into the box
export function askBuddy({ project, task, question, target, topic, draftKey, redraw }) {
  const visit = gen, mine = { id: ++asked, question, ...topic };
  buddy.pending = buddy.pending.concat([mine]);
  buddy.error = '';
  redraw();
  const failed = (why) => ({ ok: false, b: { error: why } });
  return post('/api/tasks/buddy', { project, task, question, target, ...topic }).catch((e) => failed(String(e.message || e))).then((r) => {
    if (visit !== gen) return false;   // the reader moved to another task
    buddy.pending = buddy.pending.filter((p) => p !== mine);
    if (r.ok && r.b.answer !== undefined) {
      if (!buddy.turns.some((t) => t.id === r.b.id)) buddy.turns = buddy.turns.concat([Object.assign({ kind: 'chat' }, r.b)]);
    } else {
      buddy.error = r.b.error || 'Failed';
      if (draftKey) notes.set(draftKey, buddy.error);
      const key = draftKey || 'buddy:' + task;
      if (!drafts.peek(key)) drafts.set(key, question);
    }
    redraw();
    return r.ok && r.b.answer !== undefined;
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
const rich = (s) => html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(renderRich(String(s || '')))}></div>`;

// What a proposal's button does: [label, label once used, the call]
const PROPOSALS = {
  dispatch: ['交给 Planner 执行', '✓ 已派工', (p, ctx, topic) => ctx.dispatch(p.message, p.refs, topic)],
  todos: ['+ 加入待办清单', '✓ 已加入待办', (p, ctx) => ctx.addTodos(p.title, p.items)],
  task: ['+ 新建任务', '✓ 已新建任务', (p, ctx) => ctx.declareTask(p)],
};

// A proposal's button: dispatch it to the planner, put its to-dos on the board, or declare a task. Used once;
// `onDone` runs after it succeeded.
function Proposal({ p, id, ctx, topic }) {
  const [busy, setBusy] = useState(false);
  const done = expand.get(id) === true;
  const dispatch = p.type === 'dispatch';
  const [label, used, call] = PROPOSALS[p.type];
  const run = async () => {
    setBusy(true);
    try {
      if (await call(p, ctx, topic)) expand.set(id, true);
    } finally { setBusy(false); }
  };
  const detail = dispatch ? p.message : p.type === 'task' ? p.goal : p.items.map((i) => i.text).join('\n');
  return html`<div class="bd-proposal">
    <button type="button" class="cmp-btn" data-act=${p.type} disabled=${busy || done || (dispatch && !(ctx.topicContext ? ctx.topicContext().canDispatch : ctx.canDispatch))}
      title=${detail} onClick=${run}>${done ? used : label}</button>
    <span class="bd-proposal-l">${dispatch ? p.label : p.title}</span></div>`;
}

// Keep the human input above the response, using the same attribution as Planner topics.
export function BuddyTurn({ model, ctx }) {
  const t = model.turn;
  const topic = { conversation_id: t.conversation_id || t.id, anchor_item: t.anchor_item };
  const proposals = (t.proposals || []).filter(p => PROPOSALS[p.type] && (!model.closed || p.type === 'task'));
  const message = {
    speaker: BUDDY, eid: 'buddy:' + model.key, cls: 'is-buddy',
    time: t.ts ? fmtClock(t.ts) : '', timeTitle: t.ts ? fmtFull(t.ts) : '',
    body: rich(t.answer), attrs: { 'data-turn-kind': 'chat' },
    attach: proposals.map((p, i) => html`<${Proposal} key=${i} p=${p} topic=${topic} id=${'buddy-done:' + model.key + ':' + i} ctx=${ctx} />`),
  };
  return html`<div class="topic-input"><div class="msg-muted msg-source">From You</div><div class="topic-question">${t.question}</div></div>
    <${Message} ctx=${ctx} model=${message} />`;
}

// The stream blocks of the thread, oldest first: [{ key, ts, kind: 'buddy', model }].
// `state` is the task as /api/state has it: its open findings, and whether it is closed.
export function buddyBlocks(task, state) {
  const closed = !!state && state.run === 'closed';
  return buddy.turns.map((t) => {
    const c = buddyConversation(task, t);
    return { key: c.id, ts: c.ts, kind: 'buddy', model: { turn: t, key: c.key, task, closed } };
  });
}

// What is in flight, at the end of the stream
export function BuddyPending({ model }) {
  return html`<div class="bd-pending">
    ${model.pending.map((p) => html`<div key=${p.id} class="bd-wait"><span class="bd-q">${p.question}</span> <span class="msg-muted">Buddy is thinking…</span></div>`)}
    ${model.error ? html`<div class="bd-wait qc-err">${model.error}</div>` : null}
  </div>`;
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

// ---- The next-step hint above the composer --------------------------------------------------------

const NEXT_QUESTION = '下一步该怎么做？';

// The task's one `buddy_hint` (/api/state), or nothing. [×] dismisses a patrol hint on the server and only
// folds a fallback one away here; both go at once. Props: { task, draftKey, ctx }
export function BuddyHint({ task, draftKey, ctx, onConsult }) {
  const [error, setError] = useState('');
  const [open, setOpen] = useState(false);
  const hint = task && task.buddy_hint;
  if (!hint) return null;
  const id = buddy.key + ':' + hint.id, gone = 'buddy-hint:' + id;
  if (expand.get(gone) === true) return null;
  const dismiss = async () => {
    expand.set(gone, true);
    setError('');
    if (!hint.turn_id) return;
    const [project] = buddy.key.split('/');
    const r = await post('/api/tasks/buddy', { project, task: task.id, action: 'dismiss', turn_id: hint.turn_id })
      .catch((e) => ({ ok: false, b: { error: String(e.message || e) } }));
    if (r.ok) return;
    expand.set(gone, false);   // the server still has it
    setError(r.b.error || 'Failed');
  };
  const ask = () => {
    if (!drafts.peek(draftKey)) drafts.set(draftKey, NEXT_QUESTION);
    onConsult();
    ctx.focusComposer();
  };
  const edits = (hint.doc_edits || []).map((e) => e.path);
  const unmerged = task.worktree && !task.merge && (hint.kind === 'merge' || task.drained_waiting || task.run === 'closed');
  const proposals = (hint.proposals || []).filter((p) => PROPOSALS[p.type]);
  const text = hint.text || (edits.length ? 'Buddy 更新了文档：' + edits.join('、') : '');
  return html`<div class="bd-hint" data-hint=${hint.source}>
    <div class="bd-hint-row">
      <button type="button" class=${cx('bd-hint-text', open && 'is-open')} title=${text} aria-expanded=${String(open)} onClick=${() => setOpen(!open)}>${text}</button>
      <button type="button" class="bd-hint-x" data-act="dismiss-hint" aria-label="关闭提示" title="关闭提示" onClick=${dismiss}>×</button>
    </div>
    ${error ? html`<div class="qc-err">${error}</div>` : null}
    <div class="bd-hint-acts">
      ${unmerged || edits.length ? html`<button type="button" class="cmp-btn" data-act="review-changes" onClick=${() => ctx.openDiff('')}>${unmerged ? '查看/合并改动' : '查看改动'}</button>` : null}
      ${proposals.map((p, i) => html`<${Proposal} key=${id + ':' + i} p=${p} id=${'buddy-done:' + id + ':' + i} ctx=${ctx} />`)}
      ${hint.kind === 'merge' ? null : html`<button type="button" class="cmp-btn is-ghost" data-act="ask-next" onClick=${ask}>问 Buddy</button>`}
    </div></div>`;
}

// ---- The dock -------------------------------------------------------------------------------------

// Allocate a new identity on every footer send. Inline replies keep their identity even with a fresh session.
export function newConversationId() {
  const crypto = window.crypto;
  return crypto.randomUUID?.() || Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
}

function ConversationInput({ recipient, select, canDispatch, onSend, inline, lead, ...composer }) {
  const [more, setMore] = useState(false);
  const [fresh, setFresh] = useState(false);
  const planner = canDispatch && recipient === 'planner';
  const header = busy => html`<div class="bd-recipients" role="group" aria-label="收件人">
    <button type="button" data-recipient="buddy" disabled=${busy} aria-pressed=${String(!planner)} onClick=${() => select('buddy')}>咨询 Buddy</button>
    <button type="button" data-recipient="planner" disabled=${busy || !canDispatch} aria-pressed=${String(!!planner)}
      onClick=${() => select('planner')}>${inline ? '回复 Planner' : '派工 Planner'}</button>
    <button class="bd-more" type="button" aria-label="更多" aria-expanded=${String(more)} onClick=${() => setMore(!more)}>⋯</button>
    ${more || fresh ? html`<button type="button" disabled=${busy} data-act="fresh" aria-pressed=${String(fresh)} title="仅重置模型会话，保留话题"
      onClick=${() => { setFresh(!fresh); setMore(false); }}>${fresh ? '✓ ' : ''}Start fresh</button>` : null}
  </div>`;
  const send = async (act, text) => {
    if (!text.trim()) return false;
    const ok = await onSend(act, text, fresh);
    if (ok) { setFresh(false); setMore(false); }
    return ok;
  };
  return html`<${Composer} ...${composer} header=${header} lead=${lead} compact=${inline}
    placeholder=${inline ? '继续讨论…' : '新话题，@ 引用工作项…'}
    buttons=${[{ act: planner ? 'send' : 'ask', label: '发送', title: planner ? '发送给 Planner' : '发送给 Buddy', kind: 'primary' }]}
    onAction=${send} />`;
}

export function TopicComposer({ ctx, conversationId, anchorItem, target, recipient = 'buddy', autoFocus, onEscape, replyTo }) {
  const [selected, select] = useState(null);
  if (!ctx.topicContext || !conversationId) return null;
  const { task, project, redraw, candidates, canDispatch } = ctx.topicContext();
  const draftKey = 'topic:' + project + '/' + task.id + '/' + conversationId;
  const quote = key => {
    const list = contexts.peek(draftKey);
    if (!list.some(c => c.key === key)) contexts.set(draftKey, list.concat({ key }));
  };
  const send = (act, text, fresh) => {
    const topic = { conversation_id: conversationId, anchor_item: anchorItem || undefined, fresh };
    if (act === 'send') {
      const refs = target?.kind === 'diff' ? [{ type: 'file', value: target.path, relation: 'diff' }] : undefined;
      return ctx.dispatch(text, refs, { ...topic, reply_to: replyTo });
    }
    return askBuddy({ project, task: task.id, question: text, draftKey, topic, redraw,
      target: target || (anchorItem ? { kind: 'item', item: anchorItem } : targetOf(contexts.peek(draftKey))) });
  };
  return html`<${ConversationInput} key=${draftKey} inline canDispatch=${canDispatch} draftKey=${draftKey}
    recipient=${selected || recipient} select=${select} candidates=${candidates} onPickQuote=${quote}
    autoFocus=${autoFocus} onEscape=${onEscape} onSend=${send} />`;
}

export function BuddyDock({ task, model, onAsk, onDispatch, onDrive, ctx, filter, onFilter, ...composer }) {
  const [adding, setAdding] = useState(false);
  const [recipient, select] = useState('buddy');
  const trail = html`${model ? model.drive.map((d) => html`<button type="button" key=${d.act} data-act=${d.act} class="cmp-btn is-ghost"
    onClick=${() => onDrive(d.change)}>${d.label}</button>`) : null}`;
  const lead = html`<button type="button" class="cmp-trig" data-act="add-todo" aria-label="新增待办" title="新增待办" aria-expanded=${String(adding)} onClick=${() => setAdding(!adding)}>＋</button>`;
  const send = async (act, text, fresh) => {
    const topic = { conversation_id: newConversationId(), fresh };
    const ok = await (act === 'ask' ? onAsk(text, topic) : onDispatch(fresh ? 'fresh' : 'send', text, topic));
    if (ok) select('buddy');  // execution is selected for this new topic only
    return ok;
  };
  return html`${onFilter && (filter === 'buddy' || buddy.turns.length || buddy.pending.length) ? html`<div class="bd-filter" role="group" aria-label="Filter the stream">${[['all', 'All'], ['buddy', 'Buddy']].map(([v, label]) => html`
      <button type="button" key=${v} data-filter=${v} class=${cx(filter === v && 'is-active')} aria-pressed=${String(filter === v)} onClick=${() => onFilter(v)}>${label}</button>`)}</div>` : null}
    ${adding ? html`<${QuickTodo} ctx=${ctx} />` : null}
    <${BuddyHint} key=${task && task.buddy_hint && task.id + ':' + task.buddy_hint.id} task=${task} draftKey=${composer.draftKey} ctx=${ctx} onConsult=${() => select('buddy')} />
    <${ConversationInput} ...${composer} lead=${lead} trail=${trail} status=${model && model.status ? { tone: 'dock', text: model.status } : null}
      canDispatch=${!!model?.input} recipient=${recipient} select=${select} onSend=${send} />`;
}
