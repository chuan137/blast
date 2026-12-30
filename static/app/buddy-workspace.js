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
const post = (url, body) => fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  .then((r) => r.json().catch(() => ({})).then((b) => ({ ok: r.ok, b })));

// ---- The thread of the task on screen -------------------------------------------------------------

// The filter belongs to the current task visit, just like its loaded turns.
const emptyThread = key => ({ key, turns: [], pending: [], filter: 'all', bookmarks: [], bookmarkedOnly: false });
export const buddy = emptyThread(null);
let gen = 0, asked = 0;   // gen: which visit of a task an answer belongs to; asked: ids of pending questions

// Read the task's turns; `redraw` is called when they changed
export function loadBuddy(project, task, redraw) {
  const key = project + '/' + task;
  if (buddy.key !== key) { gen += 1; Object.assign(buddy, emptyThread(key)); }
  const visit = gen;
  const loaded = fetch('/api/tasks/buddy?project=' + encodeURIComponent(project) + '&task=' + encodeURIComponent(task))
    .then((r) => r.json()).then((b) => {
      if (visit !== gen) return;
      const turns = (b.turns || []).filter(t => t.kind === 'chat');
      const changed = JSON.stringify(turns) !== JSON.stringify(buddy.turns);
      buddy.turns = turns;
      if (changed) redraw();
    }).catch(() => {});
  const marks = fetch('/api/tasks/bookmarks?project=' + encodeURIComponent(project) + '&task=' + encodeURIComponent(task))
    .then((r) => r.json()).then((b) => {
      const turns = (Array.isArray(b.turns) ? b.turns : []).filter((t) => typeof t === 'string');
      if (visit !== gen || JSON.stringify(turns) === JSON.stringify(buddy.bookmarks)) return;
      buddy.bookmarks = turns;
      redraw();
    }).catch(() => {});
  return Promise.all([loaded, marks]);
}

// Switch one turn's bookmark in the loaded set (a new array, so a stream sees the change)
export function markBookmark(turn, on) {
  const has = buddy.bookmarks.includes(turn);
  if (on && !has) buddy.bookmarks = buddy.bookmarks.concat([turn]);
  if (!on && has) buddy.bookmarks = buddy.bookmarks.filter((t) => t !== turn);
}

// A question to Buddy: shown as pending at once; a failed one goes back into the box
export function askBuddy({ project, task, question, target, topic, draftKey, redraw }) {
  const visit = gen, mine = { id: 'pending-' + ++asked, ts: Date.now() / 1000, question, target, draftKey, pending: true, ...topic };
  buddy.pending = buddy.pending.concat([mine]);
  const key = draftKey || 'buddy:' + task;
  notes.delete(key);
  redraw();
  const failed = (why) => ({ ok: false, b: { error: why } });
  return post('/api/tasks/buddy', { project, task, question, target, ...topic }).catch((e) => failed(String(e.message || e))).then((r) => {
    if (visit !== gen) return false;   // the reader moved to another task
    buddy.pending = buddy.pending.filter((p) => p !== mine);
    if (r.ok && r.b.answer !== undefined) {
      if (!buddy.turns.some((t) => t.id === r.b.id)) buddy.turns = buddy.turns.concat([Object.assign({ kind: 'chat' }, r.b)]);
    } else {
      notes.set(key, r.b.error || 'Failed');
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

export function BuddyTurn({ model, ctx, tools, answerId }) {
  const t = model.turn;
  const topic = { conversation_id: t.conversation_id || t.id, anchor_item: t.anchor_item };
  const proposals = (t.proposals || []).filter(p => PROPOSALS[p.type] && (!model.closed || p.type === 'task'));
  const message = {
    speaker: BUDDY, tools, eid: 'buddy:' + model.key, cls: 'is-buddy is-activity',
    time: t.ts ? fmtClock(t.ts) : '', timeTitle: t.ts ? fmtFull(t.ts) : '',
    leadHtml: t.pending ? undefined : renderRich(String(t.answer || '')),
    body: t.pending && html`<span class="msg-muted" role="status">思考中…</span>`,
    attrs: { 'data-turn-kind': 'chat', 'data-answer': answerId || null },
    attach: proposals.map((p, i) => html`<${Proposal} key=${i} p=${p} topic=${topic} id=${'buddy-done:' + model.key + ':' + i} ctx=${ctx} />`),
  };
  return html`<${Message} ctx=${ctx} model=${message} />`;
}

// The stream blocks of the thread, oldest first: [{ key, ts, kind: 'buddy', model }].
// `state` is the task as /api/state has it: its open findings, and whether it is closed.
export function buddyBlocks(task, state) {
  const closed = !!state && state.run === 'closed';
  return buddy.turns.concat(buddy.pending).map((t) => {
    const c = buddyConversation(task, t);
    return { key: c.id, ts: c.ts, kind: 'buddy', model: { turn: t, key: c.key, task, closed } };
  });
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
const states = { running: '运行中', queued: '排队中', idle: '未在运行', decision: '需决定', done: '已完成', closed: '已关闭', draft: '草稿', paused: '已暂停' };

export function Conclusion({ task, draftKey, ctx, onConsult, onPolicy, onResume }) {
  const c = task.timeline_status;
  const actions = {
    item: ['去处理', () => ctx.openItem(c.item, { focus: true })],
    policy: ['查看请求', () => onPolicy(c.request)],
    changes: ['查看改动', () => ctx.openDiff('')],
  };
  const action = actions[c.action];
  const active = task.active_run;
  const runningItem = active && task.items?.find(i => i.key === active.item);
  // pausing stops new steps only; the one already running finishes, so say that beside 已暂停
  const finishing = c.state === 'paused' && active && '当前步骤会跑完，之后不再启动新步骤';
  const detail = finishing || c.reason || (c.state === 'running' && active && (runningItem?.headline || active.item || active.role)) ||
    (c.state === 'done' && task.conclusion?.split('\n')[0]) || '';
  return html`<section class="conclusion" data-state=${c.state}>
    <div class="conclusion-row">
      <strong role="status">${states[c.state]}</strong>
      <span class="conclusion-reason">${detail}</span>
      ${action ? html`<button type="button" class="cmp-btn is-primary" onClick=${action[1]}>${action[0]}</button>` : null}
      ${onResume ? html`<button type="button" class="cmp-btn is-primary" data-act="resume-top" onClick=${onResume}>▶ 恢复</button>` : null}
    </div>
    <${BuddyHint} key=${task.buddy_hint?.id} task=${task} draftKey=${draftKey} ctx=${ctx} onConsult=${onConsult} />
  </section>`;
}

export function BuddyHint({ task, draftKey, ctx, onConsult }) {
  const [error, setError] = useState('');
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
  const unmerged = (!task.timeline_status || task.timeline_status.action === 'changes') && task.worktree && !task.merge && (hint.kind === 'merge' || task.drained_waiting || task.run === 'closed');
  const proposals = (hint.proposals || []).filter((p) => PROPOSALS[p.type]);
  const fallback = hint.source === 'fallback' && hint.items?.length && hint.items.map(key => {
    const item = task.items?.find(i => i.key === key);
    return '- ' + (item?.headline || key) + ' (`' + key + '`)';
  }).join('\n');
  const text = fallback || hint.text || (edits.length ? 'Buddy 更新了文档：' + edits.join('、') : '');
  return html`<details class="bd-hint" data-hint=${hint.source}><summary>查看依据</summary>
    <div class="bd-hint-row">
      <div class="bd-hint-text rich" dangerouslySetInnerHTML=${{ __html: renderRich(text) }}></div>
      <button type="button" class="bd-hint-x" data-act="dismiss-hint" aria-label="关闭提示" title="关闭提示" onClick=${dismiss}>×</button>
    </div>
    ${error ? html`<div class="qc-err">${error}</div>` : null}
    <div class="bd-hint-acts">
      ${unmerged || edits.length ? html`<button type="button" class="cmp-btn" data-act="review-changes" onClick=${() => ctx.openDiff('')}>${unmerged ? '查看/合并改动' : '查看改动'}</button>` : null}
      ${proposals.map((p, i) => html`<${Proposal} key=${id + ':' + i} p=${p} id=${'buddy-done:' + id + ':' + i} ctx=${ctx} />`)}
      ${hint.kind === 'merge' ? null : html`<button type="button" class="cmp-btn is-ghost" data-act="ask-next" onClick=${ask}>问 Buddy</button>`}
    </div></details>`;
}

// ---- The dock -------------------------------------------------------------------------------------

// A new file or branch consultation gets its own identity.
export function newConversationId() {
  const crypto = window.crypto;
  return crypto.randomUUID?.() || Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
}

function Recipients({ options, active, busy, canDispatch, select, more, onMore, children }) {
  const names = { buddy: '咨询 Buddy', dispatch: '派工 Planner', worker: '回复工作项' };
  return html`<div class="bd-recipients" role="group" aria-label="收件人">
    ${options.map(id => html`<button key=${id} type="button" data-recipient=${id} disabled=${busy || (id === 'dispatch' && !canDispatch)}
      aria-pressed=${String(id === active)} onClick=${() => select(id)}>${names[id]}</button>`)}
    ${onMore ? html`<button class="bd-more" type="button" aria-label="更多" aria-expanded=${String(more)}
      onClick=${() => onMore(!more)}>⋯</button>` : null}
    ${children}
  </div>`;
}

function ConversationInput({ recipient, select, canDispatch, onSend, inline, lead, unified, ...composer }) {
  const [more, setMore] = useState(false);
  const [fresh, setFresh] = useState(false);
  const [decision, setDecision] = useState(false);
  const planner = canDispatch && recipient === 'dispatch';
  const header = (inline || unified) ? null : busy => html`<${Recipients} busy=${busy} active=${planner ? 'dispatch' : 'buddy'}
    options=${['buddy', 'dispatch']} canDispatch=${canDispatch} select=${select} more=${more} onMore=${setMore}>
    ${more || fresh ? html`<button type="button" disabled=${busy} data-act="fresh" aria-pressed=${String(fresh)} title="仅重置模型会话，保留话题"
      onClick=${() => { setFresh(!fresh); setMore(false); }}>${fresh ? '✓ ' : ''}新会话</button>` : null}
    ${planner ? html`<button type="button" disabled=${busy} data-act="decision" aria-pressed=${String(decision)} title="把下一条消息标为决策"
      onClick=${() => setDecision(!decision)}>${decision ? '✓ ' : ''}决策</button>` : null}
  <//>`;
  const send = async (act, text) => {
    if (!text.trim()) return false;
    const ok = await onSend(act, text, fresh, planner && decision);
    if (ok) { setFresh(false); setDecision(false); setMore(false); }
    return ok;
  };
  return html`<${Composer} ...${composer} header=${header} lead=${lead} compact=${inline}
    placeholder=${unified ? 'Message Lead agent...' : (inline ? '继续讨论…' : '继续对话，@ 引用工作项…')}
    buttons=${[{ act: planner ? 'send' : 'ask', label: '发送', title: planner ? '发送给 Planner' : '发送给 Buddy', kind: 'primary' }]}
    onAction=${send} />`;
}

export function TopicComposer({ ctx, conversationId, anchorItem, target, autoFocus, onEscape, onSent }) {
  if (!ctx.topicContext || !conversationId) return null;
  const { task, project, redraw, candidates } = ctx.topicContext();
  const draftKey = 'topic:' + project + '/' + task.id + '/' + conversationId;
  const quote = key => {
    const list = contexts.peek(draftKey);
    if (!list.some(c => c.key === key)) contexts.set(draftKey, list.concat({ key }));
  };
  const send = (act, text, fresh) => {
    const topic = { conversation_id: conversationId, anchor_item: anchorItem || undefined, fresh };
    return askBuddy({ project, task: task.id, question: text, draftKey, topic, redraw,
      target: target || (anchorItem ? { kind: 'item', item: anchorItem } : targetOf(contexts.peek(draftKey))) });
  };
  return html`<${ConversationInput} key=${draftKey} inline draftKey=${draftKey} sending=${buddy.pending.some(p => p.draftKey === draftKey)}
    candidates=${candidates} onPickQuote=${quote}
    autoFocus=${autoFocus} onEscape=${onEscape} onSend=${async (...args) => {
      const ok = await send(...args);
      if (ok) onSent?.();
      return ok;
    }} />`;
}

export function BranchDock({ ctx, anchorItem, consulting, select, canReply, ...composer }) {
  const [more, setMore] = useState(false);
  const secondary = b => b.act === 'fresh' || b.act === 'drop';
  const header = busy => html`<${Recipients} busy=${busy} active=${consulting ? 'buddy' : 'worker'}
    options=${canReply ? ['worker', 'buddy'] : ['buddy']} select=${id => select(id === 'buddy')}
    more=${more} onMore=${!consulting && composer.buttons.some(secondary) ? setMore : null} />`;
  if (!consulting) return html`<${Composer} ...${composer} buttons=${more || !ctx.topicContext ? composer.buttons : composer.buttons.filter(b => !secondary(b))} header=${ctx.topicContext ? header : null} />`;
  const { project, task, redraw, candidates } = ctx.topicContext();
  const previous = ctx.topics.filter(t => t.block.kind === 'buddy' && t.topic.anchorItem === anchorItem &&
    t.block.model.turn.target?.kind !== 'diff').at(-1);
  const draftKey = composer.draftKey;
  const send = (act, question) => question.trim() && askBuddy({
    project, task: task.id, question, draftKey, redraw, target: { kind: 'item', item: anchorItem },
    topic: { conversation_id: previous?.topic.id || newConversationId(), anchor_item: anchorItem, fresh: false },
  });
  return html`<${Composer} key="buddy" header=${header} draftKey=${draftKey} candidates=${candidates}
    sending=${buddy.pending.some(p => p.draftKey === draftKey)}
    onPickQuote=${ctx.mentionItem} placeholder="在当前支线咨询 Buddy…"
    buttons=${[{ act: 'ask', label: '发送', title: '发送给 Buddy', kind: 'primary' }]} onAction=${send} />`;
}

export function BuddyDock({ task, model, onAsk, onDispatch, onDrive, recovery = [], onRecover, ctx, filter, onFilter, unified, ...composer }) {
  const [adding, setAdding] = useState(false);
  const [recipient, select] = useState('buddy');
  const trail = html`${recovery.map(({ key, role, buttons }) => buttons.map(b => html`
    <button type="button" class="cmp-btn is-ghost" data-act=${b.act} title=${b.title}
      onClick=${() => onRecover(key, b.act)}>${b.label} ${role}</button>`))}
    ${model ? model.drive.map((d) => html`<button type="button" key=${d.act} data-act=${d.act} class="cmp-btn is-ghost"
    onClick=${() => onDrive(d.change)}>${{ start: '开始', pause: '暂停', resume: '恢复' }[d.act]}</button>`) : null}`;
  const lead = html`<button type="button" class="cmp-trig" data-act="add-todo" aria-label="新增待办" title="新增待办" aria-expanded=${String(adding)} onClick=${() => setAdding(!adding)}>＋</button>`;
  const send = (act, text, fresh, decision) => {
    const topic = { conversation_id: 'task-' + (task?.id || composer.draftKey), fresh, ...(decision ? { decision: true } : null) };
    return act === 'ask' ? onAsk(text, topic) : onDispatch(fresh ? 'fresh' : 'send', text, topic);
  };
  return html`${onFilter && (filter === 'buddy' || buddy.turns.length || buddy.pending.length) ? html`<div class="bd-filter" role="group" aria-label="筛选对话">${[['all', '全部'], ['buddy', 'Buddy']].map(([v, label]) => html`
      <button type="button" key=${v} data-filter=${v} class=${cx(filter === v && 'is-active')} aria-pressed=${String(filter === v)} onClick=${() => onFilter(v)}>${label}</button>`)}</div>` : null}
    ${adding ? html`<${QuickTodo} ctx=${ctx} />` : null}
    ${!unified && !task?.timeline_status ? html`<${BuddyHint} task=${task} draftKey=${composer.draftKey} ctx=${ctx} onConsult=${() => select('buddy')} />` : null}
    <${ConversationInput} ...${composer} lead=${lead} trail=${trail} unified=${unified}
      canDispatch=${!!model?.input} recipient=${recipient} select=${select} onSend=${send} />`;
}
