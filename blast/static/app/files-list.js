// Sidebar list of companion files. Purely presentational, like tasks-list.js.
//
// row: { key, name, lines, active }
import { html } from './html.js';

const FILE_ICON = 'M13.5 3.5H7a2 2 0 00-2 2v13a2 2 0 002 2h10a2 2 0 002-2V9z M13.5 3.5V9H19';

export function FilesList({ rows, empty, onOpen }) {
  if (empty) {
    return html`<div class="px-2 py-1.5 text-[13px] text-[var(--text-faint)]">${empty}</div>`;
  }
  return rows.map((row) => html`
    <div key=${row.key} class=${'nav-item' + (row.active ? ' is-active' : '')} title=${row.key}
         onClick=${() => onOpen(row.key)}>
      <svg class="w-4 h-4 flex-shrink-0 text-[var(--text-faint)]" fill="none" stroke="currentColor"
           stroke-width="1.6" viewBox="0 0 24 24"><path stroke-linejoin="round" d=${FILE_ICON} /></svg>
      <span class="label font-mono text-[12px]">${row.name}</span>
      <span class="aside">${row.lines || ''}</span>
    </div>`);
}
