// The right panel's Timeline tab while an item is open: the main timeline compact (two lines per
// item, the open item highlighted, click to switch), and the open thread's artifacts. Also the
// "Needs you" banner, which the main timeline shows too.
//
// RightTimeline props: { needs (lib/thread.js needsYouModel), rows (compactTimeline), artifacts
//   (threadArtifacts / taskArtifacts; diffs are dropped here), title, openKey, summary (timelineSummary), onOpen(key),
//   onOpenFile(path) }
import { html } from './html.js';
import { Icon } from './icons.js';
import { ROLE_HUE, ITEM_MARK } from './lib/index.js';
import { expand } from './store.js';
import { Message } from './blocks.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');
const MARK_TONE = { done: 'green', blocked: 'amber', you: 'amber', running: 'blue' };

// needs: { count, label, items: [{ key, title }] }; compact: the right panel's one-line form
export function NeedsYou({ needs, onOpen, compact }) {
  if (!needs) return null;
  const first = needs.items[0];
  return html`<div class=${cx('needs-you', compact && 'is-compact')}>
    <span class="needs-flag">⚑</span><b>Needs you</b><span> · ${needs.label}</span>
    ${compact ? null : html`<span class="needs-items">${needs.items.map((it) => html`<button type="button" key=${it.key}
      class="needs-go" onClick=${() => onOpen(it.key)}>${it.title}</button>`)}</span>`}
    ${compact && first ? html`<button type="button" class="needs-go" onClick=${() => onOpen(first.key)}>open</button>` : null}
  </div>`;
}

function Row({ r, onOpen, fold }) {
  if (r.kind === 'group') {
    return html`<div class="rt-group" title="Feature group"><span class="rt-group-n">${r.name}</span><span class="rt-group-c">${r.count}</span></div>`;
  }
  if (r.kind === 'plan') {
    const model = { speaker: { person: false, name: 'plan', hue: ROLE_HUE.planner, title: 'planner' }, compact: true, cls: 'is-plan', title: { text: r.text } };
    return html`<${Message} model=${model} ctx=${{}} />`;
  }
  const tone = MARK_TONE[r.st] || '';
  const facts = r.facts || [];   // replies and what it waits for; a run's numbers (model, duration, cost) are on the main thread's rows
  const hue = ROLE_HUE[r.role] || 'var(--text-faint)';
  const badge = r.question
    ? { label: r.st === 'done' ? '✓' : r.st === 'dropped' ? '–' : '!', cls: 'is-' + (r.st === 'done' ? 'done' : r.st === 'dropped' || r.st === 'blocked' ? 'off' : 'open'),
      title: r.st === 'done' ? 'Resolved' : 'Waits for your answer' }
    : r.st === 'done' || r.st === 'running' ? null : { label: ITEM_MARK[r.st] || '○', cls: tone && 'is-' + tone };   // a running row says `working` in its time slot
  const model = {
    speaker: r.question ? { person: true, name: 'You', title: 'human' } : { person: false, name: r.role || 'item', hue, title: r.role || 'item' },
    compact: true, eid: null, cls: cx('is-row', r.open && 'is-open', r.st === 'planned' && 'is-planned', r.depth && 'is-nested'),
    style: r.depth ? '--depth: ' + r.depth : null,
    attrs: { role: 'button', tabindex: 0, 'data-key': r.key, 'data-depth': r.depth || 0, 'aria-expanded': r.kids ? String(!fold.folded) : null,
      onClick: () => onOpen(r.key), onKeyDown: (e) => { if (e.key === 'Enter') onOpen(r.key); } },
    time: r.meta, badge,
    // a reviewer's verdict is an icon (no pill); a container carries its fold button
    headExtra: r.verdict || r.kids ? html`${r.verdict ? html`<i class=${'msg-verdict is-' + r.verdict.tone} data-field="verdict" title=${'verdict: ' + r.verdict.v}
        aria-label=${'verdict: ' + r.verdict.v}>${r.verdict.icon}</i>` : null}
      ${r.kids ? html`<button type="button" class="rt-fold" title=${fold.folded ? 'Show the ' + r.kids + ' inside' : 'Fold the ' + r.kids + ' inside'}
        onClick=${(e) => { e.stopPropagation(); fold.toggle(); }}>${fold.folded ? '▸' : '▾'}</button>` : null}` : null,
    title: { text: r.title, tip: r.title },
    body: html`${r.accept ? html`<div class="rt-acc" title="Acceptance: the item's first constraint">${r.accept}</div>` : null}
      ${r.preview ? html`<div class=${cx('rt-pv', r.tone && 'is-' + r.tone)}>${r.preview}</div>` : null}
      ${r.owes && r.owes.length ? html`<div class="rt-owes">owes: ${r.owes.join(', ')}</div>` : null}
      ${facts.length ? html`<div class="rt-facts">${facts.map((f) => html`<span key=${f.k} class=${'rt-fact is-' + f.k}>${f.v}</span>`)}</div>` : null}
`,
  };
  return html`<${Message} model=${model} ctx=${{}} />`;
}

// Rows inside a folded container are hidden; the fold lives in the store, per task and container.
export function visibleRows(rows, taskId) {
  const folded = {}, out = [];
  const parentOf = {};
  rows.forEach((r) => { if (r.kind === 'item') parentOf[r.key] = r.parent; });
  const hidden = (r) => { for (let k = r.parent, n = 0; k && n < 50; k = parentOf[k], n++) if (expand.get('fold:' + taskId + ':' + k) === true) return true; return false; };
  rows.forEach((r) => { if (r.kind !== 'item' || !hidden(r)) out.push(r); });
  return out;
}

const KIND_MARK = { log: 'log', doc: 'md', file: '' };
function artRows(list, onOpenFile, showItem) {
  return html`<div class="rt-arts">${list.map((a) => html`<button type="button" key=${a.path} class=${cx('rt-art', 'is-' + (a.kind || 'file'))}
    title=${a.path + (a.from ? ' · ' + a.from : '') + (a.itemTitle ? ' · ' + a.itemTitle : '')} data-item=${a.item || null} onClick=${() => onOpenFile(a.path)}>
    ${KIND_MARK[a.kind] ? html`<span class="rt-art-k">${KIND_MARK[a.kind]}</span>` : html`<${Icon} name="file" />`}
    <b>${a.path.split('/').pop()}</b>${a.item ? html`<span class="rt-art-from">${a.item}</span>` : null}</button>`)}</div>`;
}
function Other({ list, taskId, openKey, onOpenFile, expandedByDefault }) {
  const k = 'rt-other:' + taskId + ':' + openKey;
  const v = expand.get(k);
  const on = v === undefined ? expandedByDefault : v;
  return html`<button type="button" class="rt-sec rt-sec-btn" aria-expanded=${String(on)} onClick=${() => expand.set(k, !on)}>
      <span>${on ? '▾' : '▸'} Other task artifacts</span><span>${list.length}</span></button>
    ${on ? artRows(list, onOpenFile) : null}`;
}
function sections(arts, openKey, taskId, title, onOpenFile) {
  if (!arts.length) return null;
  if (!openKey) {
    return html`<div class="rt-sec"><span>${title || 'Artifacts'}</span><span>${arts.length}</span></div>${artRows(arts, onOpenFile)}`;
  }
  const mine = arts.filter((a) => a.item === openKey), other = arts.filter((a) => a.item !== openKey);
  return html`${mine.length ? html`<div class="rt-sec"><span>This item</span><span>${mine.length}</span></div>${artRows(mine, onOpenFile)}` : null}
    ${other.length ? html`<${Other} list=${other} taskId=${taskId} openKey=${openKey} onOpenFile=${onOpenFile} expandedByDefault=${!mine.length} />` : null}`;
}

export function RightTimeline({ needs, rows, artifacts, title, taskId, openKey, summary, onOpen, onOpenFile }) {
  const arts = (artifacts || []).filter((a) => !a.diff);
  const fold = (r) => { const k = 'fold:' + taskId + ':' + r.key; return { folded: expand.get(k) === true, toggle: () => expand.set(k, expand.peek(k) !== true) }; };
  return html`<div class="rt">
    <div class="rt-list">${visibleRows(rows, taskId).map((r) => html`<${Row} key=${r.key} r=${r} onOpen=${onOpen} fold=${fold(r)} />`)}</div>
    ${summary ? html`<div class="rt-summary">${summary}</div>` : null}
    ${sections(arts, openKey, taskId, title, onOpenFile)}
  </div>`;
}

// The right panel's tab row while an item is open: Timeline beside the file panel.
export function RightTabs({ active, timelineCount, filesCount, changesCount, onPick }) {
  const tab = (key, label, n) => html`<button type="button" role="tab" aria-selected=${String(active === key)}
    class=${cx('rt-tab', active === key && 'is-active')} onClick=${() => onPick(key)}>${label}${n ? html` <span class="c">${n}</span>` : null}</button>`;
  return [tab('timeline', 'Timeline', timelineCount), tab('files', 'Files', filesCount),
    ...(changesCount == null ? [] : [tab('changes', 'Changes', changesCount)])];
}
