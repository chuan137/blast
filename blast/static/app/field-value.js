import { html } from './html.js';
import { RefChip, RefChips } from './file-link.js';
import { dropSummarized, fieldKind, fieldLabel, isBodyField, isCompactField, isEmpty, isFileValue, renderInline, renderRich, showVal, tone } from './lib/index.js';
import { withLegacy } from './lib/legacy-fields.js';

// A field saved under refs/ ({type: 'file', value, preview, chars}): its preview, then the link to the full text.
export function StoredFile({ value, ctx, previewOnly = false }) {
  return html`<div class="msg-stored">
    ${value.preview ? html`<div class="msg-stored-preview" dangerouslySetInnerHTML=${{ __html: renderRich(value.preview) }}></div>` : null}
    ${previewOnly ? null : html`<${RefChips} refs=${[{ type: 'file', value: value.value }]} ctx=${ctx} />`}
  </div>`;
}

export function FieldValue({ f, value, mode = 'compact', ctx }) {
  if (isEmpty(value)) return null;
  if (isFileValue(value)) {
    if (mode === 'full') return html`<${StoredFile} value=${value} ctx=${ctx} />`;
    if (!isCompactField(f)) return null;
    return html`<div class="msg-field-line is-stored" data-field=${f.name} title=${value.preview || value.value}>
      <span class="msg-field-name">${fieldLabel(f)}:</span>
      <span class="msg-field-preview" dangerouslySetInnerHTML=${{ __html: renderInline(String(value.preview || '').split(/\r?\n/)[0]) }}></span>
      <span class="msg-field-ref"><${RefChip} r=${{ type: 'file', value: value.value }} ctx=${ctx} /></span>
    </div>`;
  }
  const kind = fieldKind(f), text = showVal(value);
  if (kind === 'status') {
    return (Array.isArray(value) ? value : [value]).map((v) => html`<span key=${showVal(v)}
      class=${'msg-chip' + (tone(f, v) ? ' is-' + tone(f, v) : '')} data-field=${f.name} title=${f.name}>${showVal(v)}</span>`);
  }
  if (kind === 'ref') {
    const refs = (Array.isArray(value) ? value : [value]).map((v) => ({ type: withLegacy(f).kind || 'file', value: showVal(v) }));
    if (mode === 'full') return html`<${RefChips} refs=${refs} ctx=${ctx} />`;
    if (!isCompactField(f)) return null;
    return html`<span class="msg-chip is-pr msg-field-ref" data-field=${f.name} title=${f.name}>
      ${refs.map((r) => html`<${RefChip} key=${r.value} r=${r} ctx=${ctx} />`)}</span>`;
  }
  if (mode === 'full') return html`<div class="msg-text is-full" dangerouslySetInnerHTML=${{ __html: renderRich(text) }}></div>`;
  if (!isCompactField(f)) return null;
  return html`<div class="msg-field-line" data-field=${f.name} title=${text}>
    <span class="msg-field-name">${fieldLabel(f)}:</span>
    <span class="msg-field-preview" dangerouslySetInnerHTML=${{ __html: renderInline(text.split(/\r?\n/)[0]) }}></span>
  </div>`;
}

// Choice/status fields marked `display: chip` rendered as header pills (.msg-head > .msg-chip)
export function statusChips(rows) {
  const out = [];
  for (const { f, value } of (rows || [])) {
    if (!isCompactField(f) || isEmpty(value) || fieldKind(f) !== 'status') continue;
    if (withLegacy(f).display !== 'chip') continue;
    for (const v of (Array.isArray(value) ? value : [value])) {
      const t = tone(f, v);
      out.push({ label: showVal(v), cls: t ? 'is-' + t : '', tip: f.name, field: f.name });
    }
  }
  return out;
}

export const hasAttachFields = (rows) => (rows || []).some(({ f, value }) => isCompactField(f) && fieldKind(f) !== 'status' && !isEmpty(value));

export function CompactFields({ rows, ctx }) {
  const list = dropSummarized((rows || []).filter(({ f, value }) => isCompactField(f) && fieldKind(f) !== 'status' && !isEmpty(value)));
  if (!list.length) return null;
  const render = (kind) => list.filter(({ f }) => fieldKind(f) === kind)
    .map(({ f, value }) => html`<${FieldValue} key=${f.name} f=${f} value=${value} ctx=${ctx} />`);
  const refs = render('ref');
  return html`<div class="msg-fields msg-outcomes">
    ${render('text')}
    ${refs.length ? html`<div class="msg-tags">${refs}</div>` : null}
  </div>`;
}

export function BodyFields({ rows, ctx }) {
  return (rows || []).filter(({ f }) => isBodyField(f)).map(({ f, value }) => html`<div key=${f.name} class="msg-body-field" data-field=${f.name}>
    ${isFileValue(value) ? html`<${StoredFile} value=${value} previewOnly />`
      : html`<${FieldValue} f=${f} value=${value} mode="full" ctx=${ctx} />`}
  </div>`);
}
