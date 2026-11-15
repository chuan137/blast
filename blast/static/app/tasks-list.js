// Sidebar list of tasks. Purely presentational: the page computes which rows to show
// (filters, search, limit) and hands them over as plain data.
//
// row: { id, number, title, tip, dot, active, alert, waits, waitsTitle, runningTitle, mode, items, last }
//
// Two lines per task (docs/design/item-threads-mock-v4.html): the status dot, the title and an
// amber count of the items that wait for you; under it a faint meta line
// "t14 · auto · 4 items · 2m", where a running agent takes the place of the age.
import { html } from './html.js';
import { useTick } from './hooks.js';

export function taskMeta(row, age) {
  const parts = [];
  if (row.number) parts.push('t' + row.number);
  if (row.mode) parts.push(row.mode);
  if (row.items) parts.push(row.items + (row.items === 1 ? ' item' : ' items'));
  if (!row.runningTitle && age) parts.push(age);
  return parts.join(' · ');
}

export function TaskRow({ row, onSelect, shortAge }) {
  const age = row.last ? shortAge(row.last) : '';
  const meta = taskMeta(row, age);
  const open = () => onSelect(row.id);
  return html`
    <div class=${'task-row' + (row.active ? ' is-active' : '')} title=${row.tip}
         role="button" tabIndex="0" aria-current=${row.active ? 'true' : null}
         onClick=${open} onKeyDown=${(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); } }}>
      <div class="task-row-top">
        <span class=${'task-row-dot ' + row.dot + (row.runningTitle ? ' is-running' : '')}></span>
        <span class="task-row-title">${row.title}</span>
        ${row.alert ? html`<span class="task-row-alert" title="Process alert">!</span>` : null}
        ${row.waits ? html`<span class="task-row-waits" title=${row.waitsTitle}>${row.waits}</span>` : null}
      </div>
      ${meta || row.runningTitle ? html`
        <div class="task-row-meta">
          ${meta}
          ${row.runningTitle ? html`<span class="task-row-running">${meta ? ' · ' : ''}${row.runningTitle}</span>` : null}
        </div>` : null}
    </div>`;
}

export function TasksList({ rows, empty, toggle, onSelect, onToggleAll, shortAge }) {
  useTick(30000);
  if (empty) {
    return html`<div class="px-2 py-1.5 text-[13px] text-[var(--text-faint)]">${empty}</div>`;
  }
  return html`
    ${rows.map((row) => html`<${TaskRow} key=${row.id} row=${row} onSelect=${onSelect} shortAge=${shortAge} />`)}
    ${toggle ? html`
      <button type="button" class="nav-item w-full text-left text-[var(--text-faint)]"
              onClick=${() => onToggleAll(toggle.showAll)}>
        <span class="label">${toggle.label}</span>
      </button>` : null}`;
}
