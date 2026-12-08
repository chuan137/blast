// "Waiting for you" view: one row per thing a person must do, oldest wait first.
// Props: { tasks, now (seconds), onOpen(row) }. A row click opens its task at the card to act on.
import { html } from './html.js';
import { INBOX_KINDS, collectInbox, waitLabel } from './lib/inbox.js';

export function Inbox({ tasks, now, onOpen }) {
  const rows = collectInbox(tasks);
  const at = now || Date.now() / 1000;
  return html`
    <div class="ib">
      ${rows.length ? null : html`<div class="ib-empty" data-empty>Nothing waits for you</div>`}
      ${rows.map((r) => html`
        <div key=${r.key} class="ib-row" data-row=${r.key} data-kind=${r.kind} role="button" tabIndex="0"
             onClick=${() => onOpen(r)} onKeyDown=${(e) => { if (e.key === 'Enter') onOpen(r); }}>
          <span class=${'ib-kind is-' + r.kind} data-kind-label>${INBOX_KINDS[r.kind].label}</span>
          <span class="ib-main">
            <span class="ib-title">${r.number ? html`<span class="ib-num">t${r.number}</span> ` : null}${r.title}</span>
            <span class="ib-note">${r.note}</span>
          </span>
          <span class="ib-wait" data-wait>${waitLabel(r.since, at)}</span>
        </div>`)}
    </div>`;
}
