// Side Thread (docs/design/sidetask.md): read-only Q&A about a task, an item or a file's diff, drawn in the
// item thread's frame (#view-item + #item-dock). Asking never touches the board; only Promote sends an answer on.
import { html } from './html.js';
import { Message } from './blocks.js';
import { Composer } from './composer.js';

export const side = { task: null, target: { kind: 'task' }, turns: [], mode: 'fast', busy: false };
const CHIPS = { task: ['Summarize progress', 'What is left?'], item: ['Explain changes', 'Why this approach?'], diff: ['Explain this diff', 'Any risks or test gaps?'] };
const same = (a, b) => a.kind === b.kind && (a.item || '') === (b.item || '') && (a.path || '') === (b.path || '');
export const sideLabel = (t) => t.kind === 'item' ? '@' + t.item : t.kind === 'diff' ? t.path : 'Task';
export const mine = () => side.turns.filter((t) => same(t.target, side.target));
const post = (url, body) => fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  .then((r) => r.json().catch(() => ({})).then((b) => ({ ok: r.ok, b })));

// The saved turns of a task (also the count behind the timeline link)
export function loadTurns(project, task) {
  const key = project + '/' + task, gen = side.gen = (side.gen || 0) + 1;   // gen: which visit of a task this load belongs to
  side.task = task; side.key = key; side.turns = []; side.target = { kind: 'task' }; side.busy = false;
  return fetch('/api/tasks/sidetask?project=' + encodeURIComponent(project) + '&task=' + encodeURIComponent(task))
    .then((r) => r.json())  .then((b) => { if (side.gen === gen) side.turns = b.turns || []; }).catch(() => {});
}

// One side question; the answer is appended to the thread, never sent to a planner or an item
export function ask({ project, task, question, mode, redraw }) {
  const text = String(question || '').trim();
  if (!text || side.busy) return Promise.resolve(false);
  const gen = side.gen, target = side.target, history = mine().map((t) => ({ question: t.question, answer: t.answer }));
  side.busy = true; side.mode = mode || side.mode; redraw();
  return post('/api/tasks/sidetask', { project, task, target, question: text, mode: mode || side.mode, history }).then((r) => {
    if (side.gen !== gen) return false;   // the reader moved to another task: this answer is not theirs
    side.busy = false;
    if (r.ok && r.b.answer !== undefined) side.turns = side.turns.concat([{ target, mode: r.b.mode, question: text, answer: r.b.answer }]);
    side.error = r.ok ? '' : r.b.error || 'Failed';
    redraw();
    return r.ok;
  }).catch((e) => { if (side.gen !== gen) return false; side.busy = false; side.error = String(e.message || e); redraw(); return false; });
}

// The main timeline's one-line link, only when a side thread exists
export function SideLink({ n, onOpen }) {
  return n ? html`<button type="button" class="side-link" onClick=${onOpen}>Side · ${n} message${n === 1 ? '' : 's'} ›</button>` : null;
}

const YOU = { person: true, name: 'You', title: 'You' };
const SIDE = { name: 'side', hue: 'var(--text-sub)', title: 'Side answer (read-only)' };
const text = (s) => html`<div class="msg-text is-full" style="white-space: pre-wrap">${s}</div>`;

function Turn({ t, i, ctx }) {
  const promote = (fn) => () => fn(t.answer);
  return html`<${Message} ctx=${ctx} model=${{ speaker: YOU, eid: 'side-q' + i, body: text(t.question) }} />
    <${Message} ctx=${ctx} model=${{ speaker: SIDE, eid: 'side-a' + i, chips: [{ label: t.mode === 'deep' ? 'Deep' : 'Fast' }], body: text(t.answer),
      attach: html`<div class="side-promote">
        <button type="button" data-act="to-planner" onClick=${promote(ctx.sendPlanner)}>→ Send to Planner</button>
        ${t.target.kind === 'item' ? html`<button type="button" data-act="to-item" onClick=${promote((a) => ctx.replyItem(t.target.item, a))}>→ Reply @${t.target.item}</button>` : null}
        ${t.mode !== 'deep' ? html`<button type="button" data-act="retry-deep" onClick=${() => ctx.ask(t.question, 'deep')}>Retry with Deep</button>` : null}
      </div>` }} />`;
}

// The pinned Target card, then the question / answer rows
export function SideView({ target, turns, busy, error, ctx }) {
  return html`<div class="side-view">
    <${Message} ctx=${ctx} model=${{ speaker: { name: 'Target', hue: 'var(--text-sub)', title: 'What the questions are about' }, eid: 'side-target',
      title: { text: sideLabel(target) }, body: text('Side thread: read-only. Nothing here reaches the planner or an item until you promote an answer.') }} />
    ${turns.map((t, i) => html`<${Turn} key=${i} t=${t} i=${i} ctx=${ctx} />`)}
    ${busy ? html`<div class="side-busy">Thinking…</div>` : null}
    ${error ? html`<div class="side-busy is-err">${error}</div>` : null}
  </div>`;
}

export function SideDock({ task, target, mode, busy, ctx }) {
  const seg = (m, label) => html`<button type="button" class=${'side-mode' + (mode === m ? ' is-active' : '')} data-mode=${m} onClick=${() => ctx.setMode(m)}>${label}</button>`;
  const lead = html`<span class="side-lead">${seg('fast', 'Fast')}${seg('deep', 'Deep')}
    ${(CHIPS[target.kind] || []).map((c) => html`<button type="button" key=${c} class="side-chip" disabled=${busy} onClick=${() => ctx.ask(c)}>${c}</button>`)}</span>`;
  return html`<${Composer} draftKey=${'side:' + task} lead=${lead} placeholder=${'Ask a side question about ' + sideLabel(target) + '…'}
    buttons=${[{ act: 'ask', label: 'Ask', kind: 'primary', title: 'Read-only: nothing is sent to the planner' }]}
    onAction=${(act, q) => ctx.ask(q)} disabled=${busy} />`;
}
Object.assign(side, { loadTurns, ask, label: sideLabel });   // what the page calls, through blastUI.side
