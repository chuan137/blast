// "Waiting for you" view: one row per thing a person must do, oldest wait first.
// Props: { tasks, now (seconds), onOpen(row), ctx }. A row click opens its task at the card to act on; a to-do
// row also ticks its to-dos in place: ctx.checkItem(itemKey, patch, taskId), ctx.copyText(text). A Buddy row is
// settled in place: ctx.dismissFinding(turnId, taskId).
import { useState } from 'preact/hooks';
import { html } from './html.js';
import { ticks } from './store.js';
import { applyCheck, Commands } from './question-card.js';
import { INBOX_KINDS, collectInbox, waitLabel } from './lib/inbox.js';

function Todos({ r, ctx }) {
  const [refused, setRefused] = useState('');
  const id = r.taskId + ':' + r.item;
  const sent = ticks.get(id) || {};
  const check = async (name, on) => {
    setRefused('');
    const res = await applyCheck(id, { [name]: on }, (p) => ctx.checkItem(r.item, p, r.taskId));
    if (!res.ok) setRefused(res.error || 'Failed');
  };
  const stop = (e) => e.stopPropagation();   // a tick is not a click on the row
  return html`<div class="ib-todos" onClick=${stop} onKeyDown=${stop}>
    ${r.todos.map((t) => html`<div key=${t.name} class="ib-todo" data-todo=${t.name}>
      <label><input type="checkbox" name=${t.name} checked=${sent[t.name] === true} onChange=${(e) => check(t.name, e.target.checked)} />
        <span>${t.label}</span></label>
      <${Commands} cmds=${t.cmds} ctx=${ctx} />
    </div>`)}
    ${r.missing.length ? html`<div class="ib-note">Also to fill in: ${r.missing.join(', ')}</div>` : null}
    ${refused ? html`<div class="qc-err">${refused}</div>` : null}
  </div>`;
}

function Dismiss({ r, ctx }) {
  const [busy, setBusy] = useState(false);
  const dismiss = async (e) => {
    e.stopPropagation();
    setBusy(true);
    try { await ctx.dismissFinding(r.turn, r.taskId); } finally { setBusy(false); }
  };
  return html`<span class="ib-actions" onKeyDown=${(e) => e.stopPropagation()}>
    <button type="button" class="cmp-btn is-ghost" data-act="dismiss" disabled=${busy} onClick=${dismiss}>✓ 已知晓</button></span>`;
}

// One row: what waits, on which task, for how long. Also drawn by the phone home's "Needs you" (backlog.js).
export function InboxRow({ r, at, onOpen, ctx }) {
  return html`
    <div class="ib-row" data-row=${r.key} data-kind=${r.kind} role="button" tabIndex="0"
         onClick=${() => onOpen(r)} onKeyDown=${(e) => { if (e.key === 'Enter') onOpen(r); }}>
      <span class=${'ib-kind is-' + r.kind} data-kind-label>${INBOX_KINDS[r.kind].label}</span>
      <span class="ib-main">
        <span class="ib-title">${r.number ? html`<span class="ib-num">t${r.number}</span> ` : null}${r.title}</span>
        <span class="ib-note">${r.note}</span>
        ${r.todos ? html`<${Todos} r=${r} ctx=${ctx} />` : null}
        ${r.kind === 'buddy' ? html`<${Dismiss} r=${r} ctx=${ctx} />` : null}
      </span>
      <span class="ib-wait" data-wait>${waitLabel(r.since, at)}</span>
    </div>`;
}

export function Inbox({ tasks, now, onOpen, ctx }) {
  const rows = collectInbox(tasks);
  const at = now || Date.now() / 1000;
  return html`
    <div class="ib">
      ${rows.length ? null : html`<div class="ib-empty" data-empty>Nothing waits for you</div>`}
      ${rows.map((r) => html`<${InboxRow} key=${r.key} r=${r} at=${at} onOpen=${onOpen} ctx=${ctx} />`)}
    </div>`;
}
