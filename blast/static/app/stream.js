// The thread: blocks under one `.stream`. Switching task starts a fresh stream.
// blocks: [{ key, kind, model }] drawn by a component, or [{ key, html }] still drawn from markup.
import { h } from 'preact';
import { useState } from 'preact/hooks';
import { html } from './html.js';
import { Block } from './html-bridge.js';
import { DaySep, Message, EventRow } from './blocks.js';
import { StoryBlock, AgentCard } from './story.js';
import { NeedsYou } from './right-timeline.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');
const STATUS_MARK = { added: 'A', deleted: 'D', renamed: 'R', modified: 'M' };
function splitPath(p) {
  const s = String(p || ''), i = s.lastIndexOf('/');
  return i < 0 ? { name: s, dir: '' } : { name: s.slice(i + 1), dir: s.slice(0, i) };
}

// Collapsible Changes card at the end of the main timeline when all steps are done and the task is still open.
function ChangesCard({ model: m }) {
  const [open, setOpen] = useState(false);
  const [armed, setArmed] = useState(null);
  const [busy, setBusy] = useState(false);
  const files = m.files || [];
  const canExpand = files.length > 0;
  const runAct = (a, confirmed) => {
    if (busy) return;
    if (a.confirm && !confirmed) { setArmed(a); return; }
    setArmed(null);
    const out = a.onClick && a.onClick();
    if (out && typeof out.then === 'function') { setBusy(true); out.finally(() => setBusy(false)); }
  };
  return html`<div class=${cx('cmp-strip', 'is-in-stream', open && 'is-open')}>
    <div class="cmp-strip-head">
      ${canExpand
        ? html`<button type="button" class="cmp-strip-toggle" aria-expanded=${open} onClick=${() => setOpen((v) => !v)}>
            <span class="cmp-strip-chev" aria-hidden="true">${open ? '▾' : '▸'}</span>
            <span class="cmp-strip-t">${m.text}</span>
            <span class="cmp-strip-stat"><span class="dv-a">+${m.added || 0}</span> <span class="dv-d">−${m.deleted || 0}</span></span>
            ${m.state ? html`<span class="cmp-strip-state">${m.state}</span>` : null}
          </button>`
        : html`<span class="cmp-strip-t">${m.text}</span>`}
      <span class="cmp-gap"></span>
      ${(m.actions || []).map((a) => html`<button type="button" key=${a.act} data-act=${a.act} disabled=${busy}
        class=${cx('cmp-btn', a.kind === 'primary' ? 'is-primary' : 'is-ghost')} onClick=${() => runAct(a, false)}>${a.label}</button>`)}
    </div>
    ${armed ? html`<div class="cmp-strip-confirm">
      <span>${armed.confirm}</span>
      <span class="cmp-gap"></span>
      <button type="button" class="cmp-btn is-primary" disabled=${busy} onClick=${() => runAct(armed, true)}>Confirm</button>
      <button type="button" class="cmp-btn is-ghost" disabled=${busy} onClick=${() => setArmed(null)}>Cancel</button>
    </div>` : null}
    ${open && canExpand ? html`<div class="cmp-strip-files">${files.map((f) => {
      const { name, dir } = splitPath(f.path);
      const st = STATUS_MARK[f.status] || 'M';
      return html`<button type="button" key=${f.path} class="cmp-strip-file" title=${f.path} onClick=${() => m.onOpenFile && m.onOpenFile(f.path)}>
        <span class=${cx('cmp-strip-st', 'is-' + (f.status || 'modified'))}>${st}</span>
        <span class="cmp-strip-name">${name}</span>
        ${dir ? html`<span class="cmp-strip-dir">${dir}</span>` : null}
        <span class="cmp-gap"></span>
        <span class="cmp-strip-stat">${f.added ? html`<span class="dv-a">+${f.added}</span>` : null}${f.deleted ? html` <span class="dv-d">−${f.deleted}</span>` : null}</span>
      </button>`;
    })}</div>` : null}
  </div>`;
}

// "Needs you": the items waiting on a person, each a link to its thread. model: lib/thread.js needsYouModel
function NeedsBlock({ model, ctx }) {
  return html`<div class="needs-wrap"><${NeedsYou} needs=${model} onOpen=${ctx.openItem} /></div>`;
}

const KINDS = { sep: DaySep, msg: Message, evt: EventRow, story: StoryBlock, card: AgentCard,
  needs: NeedsBlock, changes: ChangesCard };

export function Stream({ blocks, taskId, emptyHtml, ctx }) {
  if (!blocks.length) return html`<${Block} key="empty" html=${emptyHtml} />`;
  return h('div', { class: 'stream', key: taskId }, blocks.map((b) => {
    const C = KINDS[b.kind];
    return C ? h(C, { key: b.key, model: b.model, ctx }) : h(Block, { key: b.key, html: b.html });
  }));
}
