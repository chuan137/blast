// Sidebar list of tasks. Purely presentational: the page computes which rows to show
// (filters, search, limit) and hands them over as plain data.
//
// row: { id, number, title, tip, dot, active, alert, waitsTitle, runningTitle, last }
import { html } from './html.js';
import { useTick } from './hooks.js';

const AMBER = 'color: var(--accent-amber)';
const BLUE = 'color: var(--accent-blue)';

export function TaskRow({ row, onSelect, shortAge }) {
  const age = row.last ? shortAge(row.last) : '';
  return html`
    <div class=${'nav-item' + (row.active ? ' is-active' : '')} title=${row.tip}
         onClick=${() => onSelect(row.id)}>
      <span class=${'w-1.5 h-1.5 rounded-full flex-shrink-0 ' + row.dot}></span>
      ${row.number ? html`<span class="aside mono">t${row.number}</span>` : null}
      <span class="label">${row.title}</span>
      ${row.alert ? html`<span class="aside" style=${AMBER} title="Process alert">!</span>` : null}
      ${row.waitsTitle ? html`<span class="aside" style=${AMBER} title=${row.waitsTitle}>?</span>` : null}
      ${row.runningTitle ? html`<span class="aside" style=${BLUE} title=${row.runningTitle}>●</span>` : null}
      ${age ? html`<span class="aside">${age}</span>` : null}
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
