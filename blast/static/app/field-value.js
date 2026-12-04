import { html } from './html.js';
import { RefChip, RefChips } from './file-link.js';
import { fieldKind, isBodyField, isCompactField, isEmpty, isFileValue, renderInline, renderRich, showVal, tone } from './lib/index.js';

const fieldLabel = (f) => f.name === 'test_stats' ? 'tests' : f.name;

// A field saved under refs/ ({type: 'file', value, preview, chars}): its preview, then the link to the full text.
export function StoredFile({ value, ctx }) {
  return html`<div class="msg-stored">
    ${value.preview ? html`<div class="msg-stored-preview" dangerouslySetInnerHTML=${{ __html: renderRich(value.preview) }}></div>` : null}
    <${RefChips} refs=${[{ type: 'file', value: value.value }]} ctx=${ctx} />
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
    const refs = (Array.isArray(value) ? value : [value]).map((v) => ({ type: f.kind || (f.name === 'pr' ? 'pr' : 'file'), value: showVal(v) }));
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

export function CompactFields({ rows, ctx }) {
  let list = (rows || []).filter(({ f, value }) => isCompactField(f) && !isEmpty(value));
  if (list.some(({ f }) => f.name === 'test_stats')) list = list.filter(({ f }) => f.name !== 'tests');
  if (!list.length) return null;
  const render = (kind) => list.filter(({ f }) => fieldKind(f) === kind)
    .map(({ f, value }) => html`<${FieldValue} key=${f.name} f=${f} value=${value} ctx=${ctx} />`);
  const choices = render('status'), refs = render('ref');
  return html`<div class="msg-fields msg-outcomes">
    ${render('text')}
    ${choices.length || refs.length ? html`<div class="msg-tags">${choices}${refs}</div>` : null}
  </div>`;
}

export function BodyFields({ rows, ctx }) {
  return (rows || []).filter(({ f }) => isBodyField(f)).map(({ f, value }) => html`<div key=${f.name} class="msg-body-field" data-field=${f.name}>
    <${FieldValue} f=${f} value=${value} mode="full" ctx=${ctx} />
  </div>`);
}
