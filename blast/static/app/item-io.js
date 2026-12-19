import { html } from './html.js';
import { expand } from './store.js';
import { FileLinks, RefChip, RefChips } from './file-link.js';
import { HumanCard } from './question-card.js';
import { FieldValue, BodyFields, CompactFields, hasAttachFields } from './field-value.js';
import { renderRich, renderInline, renderLead } from './lib/text.js';
import { fieldKind, formRows, isBodyField, isFileValue, showVal } from './lib/fields.js';

const raw = markup => ({ __html: markup });
const cx = (...parts) => parts.filter(Boolean).join(' ');

// The server caps the headline. Use the complete first line once on the detail card.
export function promptParts({ inputPrompt, headline }, expandTitle) {
  const prompt = inputPrompt.trim();
  const [first, ...rest] = prompt.split(/\r?\n/);
  const line = first.replace(/^(?:(?:#{1,6}|[-*+•]|\d+[.)])(?:\s+|$))+/, '').trim();
  return line === headline || (expandTitle && headline && line.startsWith(headline))
    ? { title: line, body: rest.join('\n').trim() }
    : { title: headline, body: prompt };
}

export function InputPrompt({ body, done, foldKey }) {
  if (!body) return null;
  const long = done && (body.length > 320 || body.split('\n').length > 4);
  const folded = long && !expand.get(foldKey);
  return html`<div class=${cx('th-card-in', folded && 'is-folded')}>
    <div class="th-card-in-body"><div class="msg-text is-full" dangerouslySetInnerHTML=${raw(renderRich(body))}></div></div>
    ${long ? html`<button type="button" class="th-fold-btn" aria-expanded=${!folded}
      onClick=${() => expand.set(foldKey, folded)}>${folded ? '▸ show more' : '▾ show less'}</button>` : null}
  </div>`;
}

// Hide shared run settings on timeline cards and message details.
const CARD_HIDDEN_INPUTS = new Set(['lang']);

export function InputForm({ io, ctx, density = 'full', message = false, inlineRefs = false }) {
  if (!io) return null;
  const compact = density === 'compact';
  const rows = formRows(io.inputForm).filter(({ f }) =>
    (inlineRefs || fieldKind(f) !== 'ref') && (!(compact || message) || !CARD_HIDDEN_INPUTS.has(f.name)));
  const refs = inlineRefs ? io.refs : [];
  if (!rows.length && !refs.length) return null;
  return html`<div class=${cx('io-input', compact && 'is-compact')}>
    ${rows.map(({ f, value }) => html`<div key=${f.name} class="th-card-kv" data-input=${f.name}>
      <span class="th-card-k">${f.name === 'lang' ? '语言' : f.label || f.name}</span>
      ${compact ? html`<span class="th-card-v truncate" title=${showVal(value)}>${showVal(value).split('\n')[0]}</span>`
        : html`<div class="th-card-v"><${FieldValue} f=${f} value=${value} mode="full" ctx=${ctx} /></div>`}
    </div>`)}
    <${CardAttachments} refs=${refs} ctx=${ctx} />
  </div>`;
}

// One wrapping footer per card, after the prompt and any thread controls.
export function CardAttachments({ refs = [], files = [], rows = [], inputForm, bodyFields = [], compact = false, diff, single = false, ctx }) {
  const inputs = inputForm ? formRows(inputForm).filter(({ f }) => fieldKind(f) === 'ref') : [];
  const stored = (compact ? bodyFields || [] : rows).filter(({ f, value }) => isBodyField(f) && isFileValue(value));
  const links = compact ? [] : rows.filter(({ f }) => fieldKind(f) === 'ref' && !isBodyField(f));
  const fields = compact && hasAttachFields(rows);
  const seen = new Set(stored.map(({ value }) => 'file:' + value.value));
  const unique = refs.filter(r => {
    if (!r?.value) return false;
    const key = r.type + ':' + r.value;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  const paths = (files || []).filter(f => !seen.has('file:' + f.path));
  if (!inputs.length && !stored.length && !fields && !links.length && !unique.length && !paths.length && !diff) return null;
  // beside a reply bar the footer is one row: keep the one pill that matters most (the diff; else the newest
  // output ref; else the first file) and leave the rest to the item's thread
  if (single) {
    const top = diff ? diff
      : unique.length ? html`<${RefChips} refs=${[unique[unique.length - 1]]} ctx=${ctx} />`
      : paths.length ? html`<${FileLinks} files=${[paths[0]]} cls="msg-files" ctx=${ctx} />`
      : stored.length ? html`<div data-field=${stored[0].f.name}><${RefChip} r=${stored[0].value} ctx=${ctx} /></div>` : null;
    if (top) return html`<div class="msg-attach">${top}</div>`;
  }
  return html`<div class="msg-attach">
    ${inputs.map(({ f, value }) => html`<div key=${'in:' + f.name} data-input=${f.name}>
      <${FieldValue} f=${f} value=${value} mode="full" ctx=${ctx} /></div>`)}
    ${stored.map(({ f, value }) => html`<div key=${f.name} data-field=${f.name}><${RefChip} r=${value} ctx=${ctx} /></div>`)}
    ${fields ? html`<${CompactFields} rows=${rows} ctx=${ctx} />` : null}
    ${links.map(({ f, value }) => html`<div key=${f.name} data-field=${f.name}>
      <${FieldValue} f=${f} value=${value} mode="full" ctx=${ctx} /></div>`)}
    <${RefChips} refs=${unique} ctx=${ctx} />
    <${FileLinks} files=${paths} cls="msg-files" ctx=${ctx} />
    ${diff}
  </div>`;
}

export function OutputForm({ mode = 'full', rows = [], ctx, noteText, answers, ...props }) {
  if (mode === 'editable') return html`<${HumanCard} ...${props} ctx=${ctx} />`;
  if (!answers) return html`<${BodyFields} rows=${rows} ctx=${ctx} />`;
  if (mode === 'compact') {
    return html`<div class="msg-text is-full msg-qa-list">${rows.map(({ f, value }) => html`
      <span key=${f.name} class="msg-qa-chip" data-qa=${f.name}>
        <i class="msg-qa-ok" aria-hidden="true">✓</i><span class="msg-qa-k">${f.name}:</span>
        ${isFileValue(value) ? html`<b class="msg-qa-v">${String(value.preview || '').split('\n')[0]}</b> <${RefChip} r=${value} ctx=${ctx} />`
          : html`<b class="msg-qa-v">${showVal(value)}</b>`}
      </span>`)}</div>`;
  }
  return html`<${SubmittedFields} fields=${rows.map(({ f, value }) => ({ ...f, value }))} noteText=${noteText} ctx=${ctx} />`;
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
              ${f.recommended === o ? html`<span class="qc-rec">推荐</span>` : null}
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
