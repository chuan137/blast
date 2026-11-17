// The right panel's Changes tab: header (N files changed +a -d), a source picker (the task total, or one
// item's run) and the compact per-file +/- list. Clicking a file opens its hunks (DiffFile, line numbers,
// add/delete colouring) as a file tab in the centre panel.
//
// Changes props: { data ({loading}|{error}|/api/diff payload), items ([{item, title, files, added, deleted}]),
//   source ('' = task total, else an item key), onPick(source), onOpenFile(path) }
// DiffFile props: { file (one /api/diff file) }
import { html } from './html.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');
const plural = (n, w) => n + ' ' + w + (n === 1 ? '' : 's');
const WHERE = { worktree: 'live worktree', commit: 'merged commit', branch: 'branch', run: 'item run' };

function Stat({ a, d }) {
  return html`<span class="ch-stat"><span class="ch-add">+${a}</span> <span class="ch-del">-${d}</span></span>`;
}

export function DiffFile({ file: f }) {
  return html`<section class="ch-file ch-file-view" data-path=${f.path}>
    <header class="ch-file-h"><b>${f.path}</b>${f.status !== 'modified' ? html`<span class="ch-st">${f.status}</span>` : null}
      <${Stat} a=${f.added} d=${f.deleted} /></header>
    ${f.binary ? html`<div class="ch-note">Binary file</div>` : null}
    ${f.hunks.map((h, i) => html`<div class="ch-hunk" key=${i}>
      <div class="ch-hh">${h.header}</div>
      ${h.lines.map((l, j) => html`<div class=${cx('ch-line', 'is-' + l.type)} key=${j}>
        <span class="ch-n">${l.old == null ? '' : l.old}</span><span class="ch-n">${l.new == null ? '' : l.new}</span>
        <span class="ch-sg">${l.type === 'add' ? '+' : l.type === 'del' ? '-' : ''}</span><code>${l.text}</code></div>`)}
    </div>`)}
  </section>`;
}

export function Changes({ data, items, source, onPick, onOpenFile }) {
  const picker = html`<select class="ch-pick" aria-label="Diff source" value=${source || ''} onChange=${(e) => onPick(e.target.value)}>
    <option value="" selected=${!source}>Task total</option>
    ${(items || []).map((i) => html`<option key=${i.item} value=${i.item} selected=${source === i.item}>${i.title || i.item} (+${i.added} -${i.deleted})</option>`)}
  </select>`;
  if (!data || data.loading) return html`<div class="ch">${picker}<div class="ch-note">Loading…</div></div>`;
  if (data.error) return html`<div class="ch">${picker}<div class="ch-note">${data.error}</div></div>`;
  const files = data.files || [];
  return html`<div class="ch">
    <div class="ch-head"><b>${plural(files.length, 'file')} changed</b> <${Stat} a=${data.added} d=${data.deleted} />
      ${WHERE[data.source] ? html`<span class="ch-src">${WHERE[data.source]}${data.commit ? ' ' + String(data.commit).slice(0, 8) : ''}</span>` : null}</div>
    ${picker}
    ${files.length ? html`<ul class="ch-list">${files.map((f) => html`<li key=${f.path}>
      <a href="#" data-path=${f.path} title="Open the diff of this file" onClick=${(e) => { e.preventDefault(); if (onOpenFile) onOpenFile(f.path); }}>${f.path}</a>
      <${Stat} a=${f.added} d=${f.deleted} /></li>`)}</ul>` : html`<div class="ch-note">No changes</div>`}
  </div>`;
}
