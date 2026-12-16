// A file an entry mentions: a button that opens it in the side panel, or plain text when there is nothing to open.
//
// f: { path, key, modified, interactive }
import { html } from './html.js';
import { Icon } from './icons.js';

export function FileLink({ f, ctx }) {
  const cls = 'file-link' + (f.modified ? ' is-modified' : '');
  const icon = html`<${Icon} name=${f.modified ? 'edit' : 'file'} />`;
  if (!f.interactive) {
    return html`<span class=${cls} title=${f.path + ' · ' + (f.modified ? 'Modified' : 'Referenced') + ' · no preview'}>${icon}<span class="truncate">${f.label || f.path}</span></span>`;
  }
  return html`<button type="button" class=${cls} data-path=${f.key} onClick=${() => ctx.openFile(f.key)}
    title=${f.path + ' · ' + (f.modified ? 'Modified' : 'Referenced') + ' · open in file panel'}>${icon}<span class="truncate">${f.label || f.path}</span></button>`;
}

export function FileLinks({ files, cls, ctx }) {
  if (!files || !files.length) return null;
  return html`<div class=${cls}>${files.map((f) => html`<${FileLink} key=${f.path} f=${f} ctx=${ctx} />`)}</div>`;
}

// A typed source ref (docs/design/projects.md §4.8: {type, value, relation?}), drawn by its type: a file opens in
// the side panel, a task or record links into the board, a url opens outside; a pr, commit or memory is a code chip.
// The relation ("spec", "follow-up") leads the chip.
export function RefChip({ r, ctx }) {
  const rel = r.relation ? html`<span class="ref-rel">${r.relation}</span>` : null;
  if (r.type === 'record' && /(?:^|:)r\d+\.\d+$/.test(r.value)) {
    const [project, id] = r.value.includes(':') ? r.value.split(':') : [null, r.value];
    const params = new URLSearchParams(location.search);
    if (project) params.set('project', project);
    params.set('rooms', '1');
    return html`<a class="ref-chip is-room" href=${'?' + params + '#' + encodeURIComponent(id)}>${rel}<code>${r.value}</code></a>`;
  }
  if (r.type === 'pr' && /^https?:\/\//i.test(r.value)) {
    const number = r.value.match(/\/pull\/(\d+)(?:[/?#]|$)/);
    return html`<a class="ref-chip is-pr" href=${r.value} target="_blank" rel="noopener noreferrer" title=${r.value}>
      ${rel}<span class="ref-type">pr</span> <code>${number ? number[1] : r.value}</code></a>`;
  }
  if (r.type === 'commit' && ctx.copyText) {
    const hash = /^[a-f0-9]{12,64}$/i.test(r.value) ? r.value.slice(0, 8) : r.value;
    return html`<button type="button" class="ref-chip is-commit" title=${'Copy commit ' + r.value}
      onClick=${() => ctx.copyText(r.value)}><${Icon} name="commit" />${rel}<span class="ref-type">commit</span> <code>${hash}</code></button>`;
  }
  if (r.type === 'file') {
    return html`<span class="ref-chip is-file">${rel}<${FileLink} f=${ctx.fileModel({ path: r.value, modified: false })} ctx=${ctx} /></span>`;
  }
  if (r.type === 'url') {
    return html`<a class="ref-chip is-url" href=${r.value} target="_blank" rel="noopener noreferrer" title=${r.value}>${rel}<span class="truncate">${r.value}</span></a>`;
  }
  if (r.type === 'task' || r.type === 'record') {
    const local = r.value.indexOf(':') < 0;   // <project>:t12 names another project's board
    const task = r.value.replace(/^.*:/, '').replace(/[.#].*$/, '');
    return local
      ? html`<a class=${'ref-chip is-' + r.type} data-ref=${r.value} href=${'#' + encodeURIComponent(task)} title=${r.type + ' ' + r.value}>${rel}<code>${r.value}</code></a>`
      : html`<span class=${'ref-chip is-' + r.type} title=${r.type + ' ' + r.value}>${rel}<code>${r.value}</code></span>`;
  }
  return html`<span class=${'ref-chip is-' + r.type} title=${r.type + ' ' + r.value}>${rel}<span class="ref-type">${r.type}</span> <code>${r.value}</code></span>`;
}

export function RefChips({ refs, cls, ctx }) {
  const list = (refs || []).filter((r) => r && typeof r === 'object' && r.value);
  if (!list.length) return null;
  return html`<div class=${'ref-chips ' + (cls || '')}>${list.map((r) => html`<${RefChip} key=${r.type + ':' + r.value} r=${r} ctx=${ctx} />`)}</div>`;
}
