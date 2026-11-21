// The right panel's Timeline tab while an item is open: the main timeline compact (two lines per
// item, the open item highlighted, click to switch), and the open thread's artifacts. Also the
// "Needs you" banner, which the main timeline shows too.
//
// RightTimeline props: { needs (lib/thread.js needsYouModel), rows (compactTimeline), artifacts
//   (threadArtifacts / taskArtifacts), title, onOpen(key), onOpenFile(path), onOpenDiff(item) }
import { html } from './html.js';
import { Icon } from './icons.js';
import { ROLE_HUE, ITEM_MARK } from './lib/index.js';
import { expand } from './store.js';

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
    return html`<div class="rt-plan" style=${'--hue: ' + ROLE_HUE.planner}>
      <span class="avatar" aria-hidden="true">PL</span><span><b>Plan</b> · ${r.text}</span></div>`;
  }
  const tone = MARK_TONE[r.st] || '';
  return html`<div class=${cx('rt-item', r.open && 'is-open', r.st === 'planned' && 'is-planned', r.depth && 'is-nested')} role="button" tabindex="0"
      style=${'--sb-hue: ' + (ROLE_HUE[r.role] || 'var(--text-faint)') + (r.depth ? '; --depth: ' + r.depth : '')} data-key=${r.key} data-depth=${r.depth || 0}
      aria-expanded=${r.kids ? String(!fold.folded) : null}
      onClick=${() => onOpen(r.key)} onKeyDown=${(e) => { if (e.key === 'Enter') onOpen(r.key); }}>
    ${r.question ? html`<i class=${cx('rt-mark', 'rt-q', 'is-' + (r.st === 'done' ? 'done' : r.st === 'dropped' || r.st === 'blocked' ? 'off' : 'open'))}
        title=${r.st === 'done' ? 'Resolved' : 'Waits for your answer'}>${r.st === 'done' ? '✓' : r.st === 'dropped' ? '–' : r.st === 'blocked' ? '!' : '!'}</i>`
      : html`<i class=${cx('rt-mark', tone && 'is-' + tone)}>${r.st === 'running' ? html`<${Icon} name="dots" />` : ITEM_MARK[r.st] || '○'}</i>`}
    <div class="rt-r1">${r.kids ? html`<button type="button" class="rt-fold" title=${fold.folded ? 'Show the ' + r.kids + ' inside' : 'Fold the ' + r.kids + ' inside'}
        onClick=${(e) => { e.stopPropagation(); fold.toggle(); }}>${fold.folded ? '▸' : '▾'}</button>` : null}<span class="rt-title">${r.title}</span>${r.role ? html`<span class="sb-who">${r.role}</span>` : null}
      <span class=${cx('rt-meta', r.st === 'running' && 'is-blue')}>${r.meta}</span></div>
    ${r.accept ? html`<div class="rt-acc" title="Acceptance line: first line of the payload">${r.accept}</div>` : null}
    ${r.preview ? html`<div class=${cx('rt-pv', r.tone && 'is-' + r.tone)}>${r.preview}</div>` : null}
    ${r.count || r.open ? html`<div class="rt-cnt">${r.count ? r.count + (r.count === 1 ? ' reply' : ' replies') : ''}${r.open ? (r.count ? ' · ' : '') + 'open' : ''}</div>` : null}
  </div>`;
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

export function RightTimeline({ needs, rows, artifacts, title, taskId, onOpen, onOpenFile, onOpenDiff }) {
  const fold = (r) => { const k = 'fold:' + taskId + ':' + r.key; return { folded: expand.get(k) === true, toggle: () => expand.set(k, expand.peek(k) !== true) }; };
  return html`<div class="rt">
    <div class="rt-list">${visibleRows(rows, taskId).map((r) => html`<${Row} key=${r.key} r=${r} onOpen=${onOpen} fold=${fold(r)} />`)}</div>
    ${artifacts.length ? html`<div class="rt-sec"><span>${title || 'Artifacts'}</span><span>${artifacts.length}</span></div>
      <div class="rt-arts">${artifacts.map((a) => html`<button type="button" key=${a.path} class=${cx('rt-art', a.diff && 'is-diff')} title=${a.path}
        data-diff=${a.diff ? a.item : null} onClick=${() => (a.diff && onOpenDiff ? onOpenDiff(a.item) : onOpenFile(a.path))}>
        ${a.diff ? html`<span class="rt-art-i">±</span>` : html`<${Icon} name="file" />`}
        <b>${a.path.split('/').pop()}</b><span class="rt-art-from">${a.from}</span></button>`)}</div>` : null}
  </div>`;
}

// The right panel's tab row while an item is open: Timeline beside the file panel.
export function RightTabs({ active, timelineCount, filesCount, changesCount, onPick }) {
  const tab = (key, label, n) => html`<button type="button" role="tab" aria-selected=${String(active === key)}
    class=${cx('rt-tab', active === key && 'is-active')} onClick=${() => onPick(key)}>${label}${n ? html` <span class="c">${n}</span>` : null}</button>`;
  return [tab('timeline', 'Timeline', timelineCount), tab('files', 'Files', filesCount),
    ...(changesCount == null ? [] : [tab('changes', 'Changes', changesCount)])];
}
