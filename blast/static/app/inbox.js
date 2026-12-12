import { PolicyCard } from './policy-card.js';
// Inbox action rows open the relevant task or let someone tick a checklist in place.
import { useState } from 'preact/hooks';
import { html } from './html.js';
import { ticks } from './store.js';
import { applyCheck, Commands } from './question-card.js';
import { INBOX_KINDS, waitLabel } from './lib/inbox.js';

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

// One row: what waits, on which task, for how long.
export function InboxRow({ r, at, onOpen, ctx }) {
  if (r.kind === 'policy') return html`<${PolicyCard} taskId=${r.taskId} request=${r.request} ctx=${ctx} onOpen=${() => onOpen(r)} />`;
  return html`
    <div class="ib-row" data-row=${r.key} data-kind=${r.kind} role="button" tabIndex="0"
         onClick=${() => onOpen(r)} onKeyDown=${(e) => { if (e.key === 'Enter') onOpen(r); }}>
      <span class=${'ib-kind is-' + r.kind} data-kind-label>${INBOX_KINDS[r.kind].label}</span>
      <span class="ib-main">
        <span class="ib-title">${r.number ? html`<span class="ib-num">t${r.number}</span> ` : null}${r.title}</span>
        <span class="ib-note">${r.note}</span>
        ${r.todos ? html`<${Todos} r=${r} ctx=${ctx} />` : null}
      </span>
      <span class="ib-wait" data-wait>${waitLabel(r.since, at)}</span>
    </div>`;
}
