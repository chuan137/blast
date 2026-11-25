// The small pieces around the thread: the task header's tags and constraints, the file tabs,
// <select> options, the theme icon. Each is drawn into an element that already exists in the page.
import { html } from './html.js';
import { h } from 'preact';
import { renderInline } from './lib/text.js';

export function TagChips({ tags, onPick }) {
  return tags.map((g) => html`<button type="button" key=${g} class="tag-chip" title=${'Show tasks tagged ' + g}
    onClick=${(e) => { e.stopPropagation(); onPick(g); }}>${g}</button>`);
}

// The goal card's numbered list (drawn into an <ol>); the page hides the section when there are none
export function Constraints({ list }) {
  return list.map((c, i) => html`<li key=${i} dangerouslySetInnerHTML=${{ __html: renderInline(c) }}></li>`);
}

// options: [{ value, label, selected?, disabled?, hidden? }]
export function Options({ options }) {
  return options.map((o) => html`<option key=${o.value} value=${o.value} selected=${!!o.selected} disabled=${!!o.disabled} hidden=${!!o.hidden}>${o.label}</option>`);
}

// tabs: [{ key, active, dir, name }]
export function FileTabs({ tabs, onActivate, onClose }) {
  if (!tabs.length) return html`<span class="file-tabs-empty">No file open</span>`;
  return tabs.map((t) => html`<div key=${t.key} class=${'file-tab' + (t.active ? ' is-active' : '')} role="tab" aria-selected=${String(t.active)}
      data-key=${t.key} title=${t.key} onClick=${() => onActivate(t.key)} onAuxClick=${(e) => { if (e.button === 1) onClose(t.key); }}>
    <span class="tab-label">${t.dir ? html`<span class="tab-dir">${t.dir}</span>` : null}${t.name}</span>
    <span class="tab-close" role="button" aria-label="Close" title="Close" onClick=${(e) => { e.stopPropagation(); onClose(t.key); }}>
      <svg viewBox="0 0 24 24"><path d="M7 7l10 10M17 7L7 17" /></svg></span>
  </div>`);
}

// Drawn inside the existing <svg id="theme-icon">
export function ThemeIcon({ dark }) {
  if (dark) return h('path', { d: 'M20 14.5A8 8 0 019.5 4a8 8 0 1010.5 10.5z' });
  return [
    h('circle', { key: 'c', cx: '12', cy: '12', r: '4' }),
    h('path', { key: 'p', d: 'M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4' }),
  ];
}
