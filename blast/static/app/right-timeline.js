// The right panel's Timeline tab: a restrained 1-line checklist of items (click to switch),
// followed by the task summary, input context (recorded prompt, source refs, upstream items),
// and non-diff output artifacts.
//
// RightTimeline props: { needs (lib/thread.js needsYouModel), rows (compactTimeline), artifacts
//   (threadArtifacts / taskArtifacts; diffs are dropped here), context (inputContext), title,
//   openKey, summary (timelineSummary), onOpen(key), onOpenFile(path) }
import { html } from './html.js';
import { Icon } from './icons.js';
import { expand } from './store.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');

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

function StatusGlyph({ r }) {
  if (r.st === 'running') {
    return html`<span class="rt-glyph is-running" title="Running" aria-hidden="true"><${Icon} name="dots" /></span>`;
  }
  if (r.st === 'done') {
    const failed = r.verdict && r.verdict.tone === 'fail';
    return html`<span class=${cx('rt-glyph', failed ? 'is-fail' : 'is-done')} title=${failed ? 'verdict: fail' : 'Done'} aria-hidden="true">
      ${failed ? '✕' : html`<svg viewBox="0 0 16 16"><circle cx="8" cy="8" r="6.2" /><path d="M5.2 8.2l1.9 1.9 3.7-3.9" /></svg>`}
    </span>`;
  }
  if (r.st === 'blocked' || (r.question && r.st !== 'dropped')) {
    return html`<span class="rt-glyph is-amber" title=${r.st === 'blocked' ? 'Blocked' : 'Waits for your answer'} aria-hidden="true">!</span>`;
  }
  return html`<span class="rt-glyph is-idle" title=${r.st || 'planned'} aria-hidden="true">
    <svg viewBox="0 0 16 16"><circle cx="8" cy="8" r="5.5" /></svg>
  </span>`;
}

function Row({ r, onOpen, fold }) {
  if (r.kind === 'group') {
    return html`<div class="rt-group" title="Feature group"><span class="rt-group-n">${r.name}</span><span class="rt-group-c">${r.count}</span></div>`;
  }
  if (r.kind === 'plan') {
    return html`<div class="rt-row is-plan" data-key=${r.key} role="button" tabindex="0"
      onClick=${() => onOpen(r.key)} onKeyDown=${(e) => { if (e.key === 'Enter') onOpen(r.key); }}>
      <span class="rt-glyph is-done" aria-hidden="true"><svg viewBox="0 0 16 16"><circle cx="8" cy="8" r="6.2" /><path d="M5.2 8.2l1.9 1.9 3.7-3.9" /></svg></span>
      <span class="rt-title">${r.text}</span>
    </div>`;
  }
  const active = r.st === 'running' || r.st === 'blocked' || (r.question && r.st !== 'done' && r.st !== 'dropped');
  return html`<div class=${cx('rt-row', r.open && 'is-open', r.st === 'done' && 'is-done', active && 'is-active', r.st === 'planned' && 'is-planned', r.depth && 'is-nested')}
    style=${r.depth ? '--depth: ' + r.depth : null} role="button" tabindex="0" data-key=${r.key} data-depth=${r.depth || 0}
    aria-expanded=${r.kids ? String(!fold.folded) : null} title=${r.title}
    onClick=${() => onOpen(r.key)} onKeyDown=${(e) => { if (e.key === 'Enter') onOpen(r.key); }}>
    <${StatusGlyph} r=${r} />
    <span class="rt-title">${r.title}</span>
    ${r.st === 'running' && r.meta ? html`<span class="rt-trail is-running">${r.meta}</span>` : null}
    ${r.kids ? html`<button type="button" class="rt-fold" title=${fold.folded ? 'Show the ' + r.kids + ' inside' : 'Fold the ' + r.kids + ' inside'}
      onClick=${(e) => { e.stopPropagation(); fold.toggle(); }}>${fold.folded ? '▸' : '▾'}</button>` : null}
  </div>`;
}

// Rows inside a folded container are hidden; the fold lives in the store, per task and container.
export function visibleRows(rows, taskId) {
  const out = [];
  const parentOf = {};
  rows.forEach((r) => { if (r.kind === 'item') parentOf[r.key] = r.parent; });
  const hidden = (r) => { for (let k = r.parent, n = 0; k && n < 50; k = parentOf[k], n++) if (expand.get('fold:' + taskId + ':' + k) === true) return true; return false; };
  rows.forEach((r) => { if (r.kind !== 'item' || !hidden(r)) out.push(r); });
  return out;
}

const KIND_MARK = { log: 'log', doc: 'md', file: '' };
function artRows(list, onOpenFile) {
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

function contextSection(context, onOpen, onOpenFile) {
  const list = context || [];
  if (!list.length) return null;
  return html`<div class="rt-sec"><span>Context</span><span>${list.length}</span></div>
    <div class="rt-arts rt-ctx">${list.map((c) => {
      if (c.kind === 'after') {
        return html`<button type="button" key=${'after:' + c.key} class="rt-art is-after" title=${'Upstream item: ' + c.label}
          onClick=${() => onOpen && onOpen(c.key)}>
          <span class="rt-art-k">in</span>
          <b>${c.label}</b><span class="rt-art-from">${c.note || 'after'}</span></button>`;
      }
      const isPrompt = c.kind === 'prompt';
      return html`<button type="button" key=${c.path} class=${cx('rt-art', isPrompt ? 'is-doc' : 'is-file')}
        title=${c.path + (c.note ? ' · ' + c.note : '')} onClick=${() => onOpenFile && onOpenFile(c.path)}>
        ${isPrompt ? html`<span class="rt-art-k">md</span>` : html`<${Icon} name="file" />`}
        <b>${c.label}</b>${c.note ? html`<span class="rt-art-from">${c.note}</span>` : null}</button>`;
    })}</div>`;
}

function ioCard(context, arts, openKey, taskId, title, onOpen, onOpenFile) {
  const ctxList = context || [];
  if (!ctxList.length && !arts.length) return null;
  return html`<section class="rt-io-card">
    ${ctxList.length ? html`<div class="rt-io-part">${contextSection(ctxList, onOpen, onOpenFile)}</div>` : null}
    ${arts.length ? html`<div class="rt-io-part">${sections(arts, openKey, taskId, title, onOpenFile)}</div>` : null}
  </section>`;
}

export function RightTimeline({ needs, rows, artifacts, context, title, taskId, openKey, summary, onOpen, onOpenFile }) {
  const arts = (artifacts || []).filter((a) => !a.diff);
  const fold = (r) => { const k = 'fold:' + taskId + ':' + r.key; return { folded: expand.get(k) === true, toggle: () => expand.set(k, expand.peek(k) !== true) }; };
  const list = visibleRows(rows || [], taskId);
  return html`<div class="rt">
    ${list.length ? html`<div class="rt-list">${list.map((r) => html`<${Row} key=${r.key} r=${r} onOpen=${onOpen} fold=${fold(r)} />`)}</div>` : null}
    ${summary ? html`<div class="rt-summary">${summary}</div>` : null}
    ${ioCard(context, arts, openKey, taskId, title, onOpen, onOpenFile)}
  </div>`;
}

// The right panel's tab row while an item is open: Timeline beside the file panel.
export function RightTabs({ active, timelineCount, filesCount, changesCount, onPick }) {
  const tab = (key, label, n) => html`<button type="button" role="tab" aria-selected=${String(active === key)}
    class=${cx('rt-tab', active === key && 'is-active')} onClick=${() => onPick(key)}>${label}${n ? html` <span class="c">${n}</span>` : null}</button>`;
  return [tab('timeline', 'Timeline', timelineCount), tab('files', 'Files', filesCount),
    ...(changesCount == null ? [] : [tab('changes', 'Changes', changesCount)])];
}
