// The right panel's Timeline tab: a restrained 1-line checklist of items (click to switch) with
// input context and, for the selected item, its output.
//
// RightTimeline props: { needs (lib/thread.js needsYouModel), rows (compactTimeline), context
//   (inputContext), outputs (outputContext), artifacts (fallback when outputs is omitted),
//   taskId, openKey, summary (timelineSummary), onOpen(key), onOpenFile(path), onOpenDiff(itemKey) }
import { html } from './html.js';
import { renderRich } from './lib/text.js';
import { Icon } from './icons.js';
import { expand } from './store.js';
import { FieldValue } from './field-value.js';
import { RefChip } from './file-link.js';
import { fieldKind, isEmpty, isFileValue, isShort, showVal } from './lib/fields.js';
import { withLegacy } from './lib/legacy-fields.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');

// needs: { count, label, items: [{ key, title }] }; compact: the right panel's one-line form
export function NeedsYou({ needs, onOpen, compact }) {
  if (!needs) return null;
  const first = needs.items[0];
  return html`<div class=${cx('needs-you', compact && 'is-compact')}>
    <span class="needs-flag">⚑</span><b>待处理</b><span> · ${needs.label}</span>
    ${compact ? null : html`<span class="needs-items">${needs.items.map((it) => html`<button type="button" key=${it.key}
      class="needs-go" onClick=${() => onOpen(it.key)}>${it.title}</button>`)}</span>`}
    ${compact && first ? html`<button type="button" class="needs-go" onClick=${() => onOpen(first.key)}>打开</button>` : null}
  </div>`;
}

function StatusGlyph({ r }) {
  if (r.st === 'running') {
    return html`<span class="rt-glyph is-running" title="Running" aria-hidden="true"><${Icon} name="dots" /></span>`;
  }
  if (r.st === 'done') {
    const failed = r.verdict && r.verdict.tone === 'fail';
    return html`<span class=${cx('rt-glyph', failed ? 'is-fail' : 'is-done')} title=${failed ? r.verdict.k + ': ' + r.verdict.v : 'Done'} aria-hidden="true">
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
  const active = r.st === 'running' || r.st === 'blocked' || (r.question && r.st !== 'done' && r.st !== 'dropped');
  return html`<div class=${cx('rt-row', r.open && 'is-open', r.st === 'done' && 'is-done', active && 'is-active', r.st === 'planned' && 'is-planned', r.depth && 'is-nested', r.detour && 'is-detour')}
    style=${r.depth ? '--depth: ' + r.depth : null} role="button" tabindex="0" data-key=${r.key} data-depth=${r.depth || 0}
    aria-expanded=${r.kids ? String(!fold.folded) : null} title=${(r.detour ? 'Detour · ' : '') + r.title}
    onClick=${() => onOpen(r.key)} onKeyDown=${(e) => { if (e.key === 'Enter') onOpen(r.key); }}>
    ${r.detour ? html`<span class="rt-branch" aria-hidden="true">↳</span>` : null}
    <${StatusGlyph} r=${r} />
    <span class="rt-title">${r.title}</span>
    ${r.st === 'running' && r.meta ? html`<span class="rt-trail is-running">${r.meta === 'working' ? '运行中' : r.meta}</span>` : null}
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

// A filled summary (`summary_of`) and the field it summarizes are one row: the summary, as `stats` of the other.
export function mergeSummaries(rows) {
  const id = (item, name) => (item || '') + '/' + name;
  const filled = new Map(rows.filter((r) => !isEmpty(r.value)).map((r) => [id(r.item, r.name), r]));
  const stats = new Map(), merged = new Set();
  filled.forEach((r) => {
    const target = id(r.item, withLegacy(r.field || { name: r.name }).summary_of);
    if (!filled.has(target)) return;
    stats.set(target, showVal(r.value));
    merged.add(r);
  });
  return rows.filter((r) => !merged.has(r)).map((r) => (stats.has(id(r.item, r.name)) ? { ...r, stats: stats.get(id(r.item, r.name)) } : r));
}

// Panel rows show a ref file by its name; the whole path stays in the tooltip.
function refCtx(onOpenFile) {
  return { openFile: onOpenFile, fileModel: (f) => ({ ...f, key: f.path, label: f.path.split('/').pop(), interactive: !!onOpenFile }) };
}

// A collapsed value reads as prose: drop markdown markers and run its lines together (CSS clamps it).
function plain(text) {
  return String(text).split(/\r?\n/)
    .map((l) => l.replace(/^\s*(?:#{1,6}\s+|>\s?|[-*+]\s+|\d+\.\s+)/, '').replace(/\*\*|__|`/g, '').trim())
    .filter(Boolean).join(' ');
}

function FieldRow({ row, taskId, openKey, onOpenFile }) {
  const key = 'field:' + taskId + ':' + (row.item || openKey || '') + ':' + row.name;
  const field = row.field || { name: row.name };
  const isFile = isFileValue(row.value);   // saved under refs/: its preview and a RefChip, never its JSON
  const short = row.stats !== undefined;   // the summary says it; a stored file holds the details
  const simple = short ? isFile : typeof row.value !== 'object' && isShort(row.value) && fieldKind(field) !== 'ref';
  const stored = simple ? undefined : expand.get(key);
  const open = !simple && (stored === undefined ? !short && !!openKey && !!row.summarized : stored === true);
  const id = 'rt-' + encodeURIComponent(key);
  const ctx = refCtx(onOpenFile);
  const title = row.name + (row.locked ? ' · locked input' : '') + (row.note ? ' · ' + row.note : '');
  const preview = plain(short ? row.stats : isFile ? row.value.preview || '' : showVal(row.value));
  const tone = /^pass(ed)?$/i.test(preview) ? 'is-pass' : /^fail(ed)?$/i.test(preview) ? 'is-fail' : '';
  const labels = html`
      <span class="rt-field-name">${row.name}</span>
      ${open ? null : html`<span class=${cx('rt-field-preview', short && 'is-stats', tone)} title=${preview}>${preview}</span>`}
      ${row.locked ? html`<span class="rt-field-lock">已锁定</span>` : null}
      ${row.note ? html`<span class="rt-art-from">${row.note}</span>` : null}
    `;
  const head = simple ? html`<div class="rt-art rt-field-head is-simple" title=${title}>${labels}</div>`
    : html`<button type="button" class="rt-art rt-field-head" aria-expanded=${String(open)} aria-controls=${id}
      title=${title} onClick=${() => expand.set(key, !open)}>
      <span class="rt-io-ic" aria-hidden="true">${open ? '▾' : '▸'}</span>
      ${labels}
    </button>`;
  return html`<div class=${cx('rt-field', row.locked && 'is-locked')} data-field=${row.name} data-item=${row.item || openKey} data-locked=${String(!!row.locked)}>
    ${isFile && !open ? html`<div class="rt-field-line">${head}<span class="rt-field-chip"><${RefChip} r=${{ type: 'file', value: row.value.value }} ctx=${ctx} /></span></div>` : head}
    ${open ? html`<div class="rt-field-body" id=${id}><${FieldValue} f=${field} value=${row.value} mode="full" ctx=${ctx} /></div>` : null}
  </div>`;
}

// A ref in the panel. A commit is its icon and hash; the relation ("report commit") stays in the tooltip.
function refRow(ref, onOpenFile) {
  const key = ref.type + ':' + ref.value;
  if (ref.type === 'commit') {
    return html`<div class="rt-art rt-commit" key=${key} title=${(ref.relation || 'commit') + ' ' + ref.value}>
      <span class="rt-io-ic" aria-hidden="true"><${Icon} name="commit" /></span><span class="ref-chip is-commit"><code>${ref.value}</code></span></div>`;
  }
  return html`<div class="rt-art rt-ref" key=${key}><${RefChip} r=${ref} ctx=${refCtx(onOpenFile)} /></div>`;
}

function inputRows(list, onOpen, onOpenFile, scope, title) {
  // Beside form fields, a file or upstream item reads like one: its relation in the name column, itself in the value column.
  const keyed = list.some((c) => c.kind === 'field');
  const cells = (c, fallback) => (keyed
    ? html`<span class="rt-field-name">${c.note || fallback}</span><span class="rt-art-label">${c.label}</span>`
    : html`<span class="rt-art-label">${c.label}</span>${c.note ? html`<span class="rt-art-from">${c.note}</span>` : null}`);
  return html`<div class="rt-sec"><span>${title}</span><span>${list.length}</span></div>
    <div class="rt-arts rt-ctx">${list.map((c) => {
      if (c.kind === 'instruction') {   // the first line is the summary, so the body starts after it
        const [head, ...rest] = c.text.trim().split('\n');
        const body = rest.join('\n').trim();
        return html`<details class="rt-instruction">
          <summary><span>${plain(head)}</span></summary>
          ${body ? html`<div class="rt-field-body" dangerouslySetInnerHTML=${{ __html: renderRich(body) }}></div>` : null}</details>`;
      }
      if (c.ref) return refRow(c.ref, onOpenFile);
      if (c.kind === 'field') return html`<${FieldRow} key=${'field:' + c.item + ':' + c.name} row=${c} ...${scope} onOpenFile=${onOpenFile} />`;
      if (c.kind === 'after') {
        return html`<button type="button" key=${'after:' + c.key} class="rt-art is-after" title=${'Upstream item: ' + c.label}
          onClick=${() => onOpen && onOpen(c.key)}>
          <span class="rt-io-ic" aria-hidden="true">↳</span>
          ${cells(c, 'after')}</button>`;
      }
      return html`<button type="button" key=${c.path} class=${cx('rt-art', c.kind === 'prompt' ? 'is-prompt' : 'is-file')}
        title=${c.path + (c.note ? ' · ' + c.note : '')} onClick=${() => onOpenFile && onOpenFile(c.path)}>
        <span class="rt-io-ic" aria-hidden="true"><${Icon} name="file" /></span>
        ${cells(c, 'file')}</button>`;
    })}</div>`;
}

function outputRows(list, onOpenFile, onOpenDiff, scope, title) {
  return html`<div class="rt-sec"><span>${title}</span><span>${list.length}</span></div>
    <div class="rt-arts rt-out">${list.map((o) => {
      if (o.kind === 'ref') return refRow(o.ref, onOpenFile);
      if (o.kind === 'field') return html`<${FieldRow} key=${'field:' + o.item + ':' + o.name} row=${o} ...${scope} onOpenFile=${onOpenFile} />`;
      if (o.kind === 'diff') {   // path: one run's own diff file; else the item's (or task's) diff in Changes
        return html`<button type="button" key=${'diff:' + (o.item || 'task')} class="rt-art is-diff"
          title=${o.path ? 'Open the diff of turn ' + o.turn + ': ' + o.path : o.cumulative ? 'Cumulative: every turn of this item, not only the picked one' : 'Open diff in Changes tab'}
          onClick=${() => (o.path ? onOpenFile && onOpenFile(o.path) : onOpenDiff && onOpenDiff(o.item || ''))}>
          <span class="rt-io-ic" aria-hidden="true">±</span>
          <span class="rt-art-label">${o.files} changed${o.path ? ' · turn ' + o.turn : ''}</span>
          ${o.cumulative ? html`<span class="rt-art-from rt-io-cum">累计</span>` : null}
          <span class="rt-art-from rt-io-stat">${o.path ? null : html`<span class="dv-a">+${o.added}</span> <span class="dv-d">-${o.deleted}</span>`}<span class="rt-io-chev">›</span></span></button>`;
      }
      return html`<button type="button" key=${o.path} class=${cx('rt-art', o.fileKind ? 'is-' + o.fileKind : 'is-file')}
        title=${o.path + (o.note ? ' · ' + o.note : '')} onClick=${() => onOpenFile && onOpenFile(o.path)}>
        <span class="rt-io-ic" aria-hidden="true"><${Icon} name="file" /></span>
        <span class="rt-art-label">${o.label}</span>${o.note ? html`<span class="rt-art-from">${o.note}</span>` : null}</button>`;
    })}</div>`;
}

function fallbackOutputs(artifacts, openKey) {
  const pick = (artifacts || []).filter((a) => !a.diff && a.item === openKey);
  return pick.map((a) => ({
    kind: 'file', path: a.path, label: a.path.split('/').pop(),
    note: a.kind === 'log' ? 'log' : /handoff/.test(a.path) ? 'handoff' : '',
    fileKind: a.kind || 'file',
  }));
}

function ioCard(context, outList, onOpen, onOpenFile, onOpenDiff, scope) {
  const prompt = c => c.kind === 'instruction' || c.kind === 'prompt';
  const prompts = (context || []).filter(prompt);
  const inList = (context || []).filter(c => !prompt(c));
  const fields = mergeSummaries(outList.filter(o => o.kind === 'field'));
  const refs = outList.filter(o => o.kind !== 'field');
  if (!inList.length && !outList.length && !prompts.length) return null;
  return html`<section class="rt-io-card">
    ${prompts.length ? html`<div class="rt-io-part">${inputRows(prompts, onOpen, onOpenFile, scope, '输入提示')}</div>` : null}
    ${inList.length ? html`<div class="rt-io-part">${inputRows(inList, onOpen, onOpenFile, scope, scope.openKey ? '输入表单' : '输入')}</div>` : null}
    ${fields.length ? html`<div class="rt-io-part">${outputRows(fields, onOpenFile, onOpenDiff, scope, '输出表单')}</div>` : null}
    ${refs.length ? html`<div class="rt-io-part">${outputRows(refs, onOpenFile, onOpenDiff, scope, '引用')}</div>` : null}
  </section>`;
}

export function RightTimeline({ needs, rows, artifacts, context, outputs, taskId, openKey, onOpen, onOpenFile, onOpenDiff }) {
  const outList = !openKey ? [] : outputs !== undefined ? (outputs || []) : fallbackOutputs(artifacts, openKey);
  const fold = (r) => { const k = 'fold:' + taskId + ':' + r.key; return { folded: expand.get(k) === true, toggle: () => expand.set(k, expand.peek(k) !== true) }; };
  const list = visibleRows(rows || [], taskId);
  return html`<div class="rt">
    ${list.length ? html`<div class="rt-list">${list.map((r) => html`<${Row} key=${r.key} r=${r} onOpen=${onOpen} fold=${fold(r)} />`)}</div>` : null}
    ${ioCard(context, outList, onOpen, onOpenFile, onOpenDiff, { taskId, openKey })}
  </div>`;
}

// The right panel's tab row while an item is open: Timeline beside the file panel.
// hasThread: show the Conversation tab (sibling to Timeline/Files/Changes) when there are items to discuss.
export function RightTabs({ active, timelineCount, filesCount, changesCount, hasThread, onPick }) {
  const tab = (key, label, n) => html`<button type="button" role="tab" data-tab=${key} aria-selected=${String(active === key)}
    class=${cx('rt-tab', active === key && 'is-active')} onClick=${() => onPick(key)}>${label}${n ? html` <span class="c">${n}</span>` : null}</button>`;
  return [tab('timeline', '时间线', timelineCount), tab('files', '文件', filesCount),
    ...(changesCount == null ? [] : [tab('changes', '改动', changesCount)]),
    ...(hasThread ? [tab('conversation', '对话')] : [])];
}
