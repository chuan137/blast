import { html } from './html.js';
import { expand } from './store.js';
import { RefChip, RefChips } from './file-link.js';
import { HumanCard } from './question-card.js';
import { FieldValue, BodyFields, statusChips } from './field-value.js';
import { renderRich, renderInline, renderLead } from './lib/text.js';
import { formRows, isBodyField, isFileValue, showVal } from './lib/fields.js';

const raw = markup => ({ __html: markup });
const cx = (...parts) => parts.filter(Boolean).join(' ');

// The header already carries the first line. Retain a long first line if the headline was shortened.
export function InputPrompt({ io, done, foldKey, density = 'full' }) {
  if (density === 'compact') return html`<span>${io.headline}</span>`;
  const prompt = io.inputPrompt.trim();
  const [first, ...rest] = prompt.split(/\r?\n/);
  const body = first.replace(/^(?:#{1,6}|[-*+]|\d+[.)])\s+/, '').trim() === io.headline
    ? rest.join('\n').trim() : prompt;
  if (!body) return null;
  const long = done && (body.length > 320 || rest.length > 4);
  const folded = long && !expand.get(foldKey);
  return html`<div class=${cx('th-card-in', folded && 'is-folded')}>
    <div class="th-card-in-body"><div class="msg-text is-full" dangerouslySetInnerHTML=${raw(renderRich(body))}></div></div>
    ${long ? html`<button type="button" class="th-fold-btn" aria-expanded=${!folded}
      onClick=${() => expand.set(foldKey, folded)}>${folded ? '▸ show more' : '▾ show less'}</button>` : null}
  </div>`;
}

// Run settings that every step carries (the fleet's shared `lang`): noise on a timeline card, so only
// the full view (the item inspector) lists them.
const CARD_HIDDEN_INPUTS = new Set(['lang']);

export function InputForm({ io, ctx, density = 'full' }) {
  if (!io) return null;
  const compact = density === 'compact';
  const rows = formRows(io.inputForm).filter(({ f }) => !compact || !CARD_HIDDEN_INPUTS.has(f.name)), refs = io.refs;
  if (!rows.length && !refs.length) return null;
  return html`<div class=${cx('io-input', compact && 'is-compact')}>
    ${rows.map(({ f, value }) => html`<div key=${f.name} class="th-card-kv" data-input=${f.name}>
      <span class="th-card-k">${f.label || f.name}</span>
      ${compact ? html`<span class="th-card-v truncate" title=${showVal(value)}>${showVal(value).split('\n')[0]}</span>`
        : html`<div class="th-card-v"><${FieldValue} f=${f} value=${value} mode="full" ctx=${ctx} /></div>`}
    </div>`)}
    <${RefChips} refs=${refs} ctx=${ctx} />
  </div>`;
}

// The message header owns chip fields. Every other submitted field is shown in full in a thread.
export function OutputForm({ mode = 'full', rows = [], ctx, noteText, answers, ...props }) {
  if (mode === 'editable') return html`<${HumanCard} ...${props} ctx=${ctx} />`;
  if (mode === 'compact') {
    if (!answers) return html`<${BodyFields} rows=${rows} ctx=${ctx} />`;
    return html`<div class="msg-text is-full msg-qa-list">${rows.map(({ f, value }) => html`
      <span key=${f.name} class="msg-qa-chip" data-qa=${f.name}>
        <i class="msg-qa-ok" aria-hidden="true">✓</i><span class="msg-qa-k">${f.name}:</span>
        ${isFileValue(value) ? html`<b class="msg-qa-v">${String(value.preview || '').split('\n')[0]}</b> <${RefChip} r=${value} ctx=${ctx} />`
          : html`<b class="msg-qa-v">${showVal(value)}</b>`}
      </span>`)}</div>`;
  }
  if (answers) return html`<${SubmittedFields} fields=${rows.map(({ f, value }) => ({ ...f, value }))} noteText=${noteText} ctx=${ctx} />`;
  const chips = new Set(statusChips(rows).map(c => c.field));
  const details = rows.filter(({ f }) => !chips.has(f.name) && !isBodyField(f));
  return html`<${BodyFields} rows=${rows} ctx=${ctx} />
    ${details.map(({ f, value }) => html`<div class="th-card-sec" key=${f.name} data-field=${f.name}>
      <div class="th-card-k">${f.label || f.name}</div>
      <${FieldValue} f=${f} value=${value} mode="full" ctx=${ctx} />
    </div>`)}`;
}

function SubmittedFields({ fields, noteText, ctx }) {
  if (!fields || !fields.length) return null;
  const multiQ = fields.length > 1;
  const renderAnswer = (f) => {
    if (f.type === 'choice') {
      const picked = Array.isArray(f.value) ? f.value : f.value !== undefined && f.value !== null && f.value !== '' ? [f.value] : [];
      const opts = f.options || [];
      const chosenOpts = opts.filter((o) => picked.indexOf(o) >= 0);
      const notes = f.option_notes || {};
      const offList = picked.filter((x) => opts.indexOf(x) < 0);
      if (!chosenOpts.length && !offList.length) return html`<div class="msg-muted">No answer</div>`;
      return html`<div class="th-qa-opts">
        ${chosenOpts.map((o) => html`<div key=${o} class="th-qa-opt is-picked">
          <span class="th-qa-mark is-picked" aria-hidden="true">✓</span>
          <span class="qc-ot">
            <span class="qc-oh">
              <span class="qc-ov">${o}</span>
              ${f.recommended === o ? html`<span class="qc-rec">recommended</span>` : null}
            </span>
            ${notes[o] ? html`<span class="qc-note" dangerouslySetInnerHTML=${raw(renderInline(notes[o]))}></span>` : null}
          </span>
        </div>`)}
        ${offList.map((val) => html`<div key=${'other:' + val} class="th-qa-opt is-picked is-other">
          <span class="th-qa-mark is-picked" aria-hidden="true">✓</span>
          <span class="qc-ot">
            <span class="qc-oh">
              <span class="qc-ov">${val}</span>
              <span class="th-qa-chosen">other</span>
            </span>
          </span>
        </div>`)}
      </div>`;
    }
    return html`<div class="th-qa-ans">
      <span class="th-qa-mark is-picked" aria-hidden="true">✓</span>
      <div class="th-qa-ans-v"><${FieldValue} f=${f} value=${f.value} mode="full" ctx=${ctx} /></div>
    </div>`;
  };
  return html`<div class="th-qa">
    ${fields.map((f, idx) => html`<div key=${f.name} class=${cx('th-qa-item', multiQ && 'is-step')} data-field=${f.name} data-type=${f.type}>
      <div class="th-qa-q">
        ${multiQ ? html`<span class="qc-step">${idx + 1}</span>` : null}
        <span class="th-qa-l" dangerouslySetInnerHTML=${raw(renderInline(f.label || f.name))}></span>
      </div>
      ${f.background ? html`<div class="qc-bg rich" data-bg=${f.name} dangerouslySetInnerHTML=${raw(renderRich(f.background))}></div>` : null}
      ${renderAnswer(f)}
    </div>`)}
    ${noteText ? html`<div class="th-qa-note">
      <div class="th-qa-note-l">Note</div>
      <div class="msg-text is-full" dangerouslySetInnerHTML=${raw(renderLead(noteText))}></div>
    </div>` : null}
  </div>`;
}

// A reply links to the original item and leaves both turns in the timeline.
export function MessageSource({ source, ctx }) {
  if (!source) return null;
  const { author, via, replyTo, key } = source;
  return html`<div class="msg-muted msg-source">From ${author}${via ? ' via ' + via : ''}
    ${replyTo && key ? html`<button type="button" class="msg-btn" title=${replyTo}
      onClick=${e => { e.stopPropagation(); ctx.openItem(key, { replyTo }); }}>In reply to ${key}</button>`
      : replyTo ? ' · in reply to ' + replyTo : null}</div>`;
}
