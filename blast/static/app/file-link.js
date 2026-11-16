// A file an entry mentions: a button that opens it in the side panel, or plain text when there is nothing to open.
//
// f: { path, key, modified, interactive }
import { html } from './html.js';
import { Icon } from './icons.js';

export function FileLink({ f, ctx }) {
  const cls = 'file-link' + (f.modified ? ' is-modified' : '');
  const icon = html`<${Icon} name=${f.modified ? 'edit' : 'file'} />`;
  if (!f.interactive) {
    return html`<span class=${cls} title=${f.path + ' · ' + (f.modified ? 'Modified' : 'Referenced') + ' · no preview'}>${icon}<span class="truncate">${f.path}</span></span>`;
  }
  return html`<button type="button" class=${cls} data-path=${f.key} onClick=${() => ctx.openFile(f.key)}
    title=${f.path + ' · ' + (f.modified ? 'Modified' : 'Referenced') + ' · open in file panel'}>${icon}<span class="truncate">${f.path}</span></button>`;
}

export function FileLinks({ files, cls, ctx }) {
  if (!files || !files.length) return null;
  return html`<div class=${cls}>${files.map((f) => html`<${FileLink} key=${f.path} f=${f} ctx=${ctx} />`)}</div>`;
}
