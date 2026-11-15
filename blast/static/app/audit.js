// Audit view: totals across the board and the process alerts.
//
// stats: { tasks, entries, alerts }; alerts: [{ task, label, severity }]
import { html } from './html.js';

export function Audit({ stats, alerts, onSelect }) {
  return html`
    <div class="audit-stats">
      <div><div class="meta">Tasks</div><div class="num">${stats.tasks}</div></div>
      <div><div class="meta">Entries</div><div class="num">${stats.entries}</div></div>
      <div><div class="meta">Governance alerts</div>
        <div class="num" style=${alerts.length ? 'color: var(--accent-amber)' : null}>${alerts.length}</div></div>
    </div>
    <div class="section-label" style="padding-left: 8px; padding-right: 8px">Process alerts</div>
    ${alerts.length ? alerts.map((a, i) => html`
      <div class="audit-row" key=${i}>
        <div class="flex items-center gap-3 min-w-0">
          <button onClick=${() => onSelect(a.task)} class="font-mono text-[var(--accent-blue)] hover:underline">${a.task}</button>
          <span class="text-[var(--text-sub)] truncate">${a.label}</span>
        </div>
        <span class="text-[var(--accent-amber)]">${a.severity}</span>
      </div>`) : html`<div class="px-2 meta">None detected.</div>`}`;
}
