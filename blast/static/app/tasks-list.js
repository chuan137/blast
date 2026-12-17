// Sidebar list of tasks. Purely presentational: the page computes which rows to show
// (filters, search, limit) and hands them over as plain data.
//
// row: { id, number, title, tip, dot, active, alert, waits, waitsTitle, runningTitle, mode, items, links, last }
// links: [{ type, label, task, held }] drawn as chips under the meta line (blocks, part-of, relates)
//
// Two lines per task: the status dot, the title and an
// amber count of the items that wait for you; under it a faint meta line
// "t14 · 2m", where a running agent takes the place of the age.
import { html } from './html.js';
import { useTick } from './hooks.js';

export function taskMeta(row, age) {
  const parts = [];
  if (row.number) parts.push('t' + row.number);
  if (!row.runningTitle && age) parts.push(age);
  return parts.join(' · ');
}

// "设计：降低 planner 单次运行…" → tag "设计" + title "降低 planner 单次运行…". The shared prefix
// would otherwise take the most readable part of every row and leave the telling words truncated.
// Only a short, space-free word before a colon counts; anything else stays one title.
export function splitTitle(title) {
  const m = /^([^\s：:]{1,8})[：:]\s*(\S.*)$/.exec(String(title || ''));
  return m ? { cat: m[1], rest: m[2] } : { cat: '', rest: String(title || '') };
}

export function TaskRow({ row, onSelect, shortAge }) {
  const age = row.last ? shortAge(row.last) : '';
  const { cat, rest } = splitTitle(row.title);
  const meta = taskMeta(row, age);
  const open = () => onSelect(row.id);
  const links = row.links || [];
  const related = links.filter(l => l.type === 'relates');
  const visible = related.length < 3 ? links : links.filter(l => l.type !== 'relates');
  const labels = { blocks: '阻塞', 'blocked by': '受阻于', 'part-of': '属于', 'has part': '包含', relates: '关联' };
  return html`
    <div class=${'task-row' + (row.active ? ' is-active' : '')} title=${row.tip}
         role="button" tabIndex="0" aria-current=${row.active ? 'true' : null}
         onClick=${open} onKeyDown=${(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); } }}>
      <div class="task-row-top">
        <span class=${'task-row-dot ' + row.dot + (row.runningTitle ? ' is-running' : '')}></span>
        ${cat ? html`<span class="task-row-cat">${cat}</span>` : null}
        <span class="task-row-title">${rest}</span>
        ${row.waits ? html`<span class="task-row-waits" title=${row.waitsTitle}>${row.waits}</span>` : null}
      </div>
      ${meta || row.runningTitle ? html`
        <div class="task-row-meta">
          ${meta ? html`<span class="task-row-facts">${meta}${row.runningTitle ? ' · ' : ''}</span>` : null}${row.runningTitle
            ? html`<span class="task-row-running">${row.runningTitle}</span>` : null}
        </div>` : null}
      ${row.links && row.links.length ? html`
        <div class="task-row-links">
          ${visible.map((l) => html`<span key=${l.label + l.task} class=${'link-chip link-' + l.type + (l.held ? ' is-held' : '')}
              title=${l.held ? '等待 ' + l.task + ' 解决' : labels[l.label] + ' ' + l.task}>${labels[l.label] || l.label} ${l.task}</span>`)}
          ${related.length >= 3 ? html`<span class="link-chip link-relates" title=${related.map(l => l.task).join('、')}>关联 ${related.length}</span>` : null}
        </div>` : null}
    </div>`;
}

export function TasksList({ rows, empty, note, toggle, onSelect, onToggleAll, shortAge }) {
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
      </button>` : null}
    ${note ? html`<div class="px-2 py-1.5 text-[12px] text-[var(--text-faint)]">${note}</div>` : null}`;
}
