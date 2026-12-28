// The right panel's view of what a ref chip names: a record or a task, read without moving the main column.
//
// RefPeek props: { model: { ref, title, meta, points, goal, fields, refs, href }, onBack(), ctx: { openFile, fileModel } }
import { html } from './html.js';
import { renderRich } from './lib/text.js';
import { RefChips } from './file-link.js';

const rich = (text) => html`<div class="msg-text is-full" dangerouslySetInnerHTML=${{ __html: renderRich(text) }}></div>`;

export function RefPeek({ model, onBack, ctx }) {
  const m = model;
  return html`<div class="rp" key=${m.ref} data-peek=${m.ref}>
    <div class="rp-bar">
      <button type="button" class="rp-back" onClick=${onBack}>← Back</button>
      <code>${m.ref}</code>
      ${m.href ? html`<a class="rp-open" href=${m.href} title="Show it in the main column">Open ↗</a>` : null}
    </div>
    <div class="rp-meta">${m.meta.filter(Boolean).join(' · ')}</div>
    <div class="rp-title">${m.title}</div>
    ${m.points.length ? html`<ul class="rp-points">${m.points.map((p, i) => html`<li key=${i}>${rich(p)}</li>`)}</ul>` : null}
    ${m.goal ? rich(m.goal) : null}
    ${m.fields.map(([k, v]) => html`<div class="rp-field" key=${k}><div class="rt-sec"><span>${k}</span></div>${rich(v)}</div>`)}
    <${RefChips} refs=${m.refs} ctx=${ctx} />
  </div>`;
}
