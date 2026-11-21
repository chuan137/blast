// The form card of an open `role: human` item (docs/design/work-item-forms.md §3.4): its goal, then one input
// per field the person fills (text, choice, number, ref), a Submit that writes the REPORT. The agent's proposed
// conclusion prefills the free-text field; the person confirms it by submitting. Once submitted the card shows
// what was filed, read-only.
//
// props: { task, item, thread, ctx }; ctx.submitForm(itemKey, body) => Promise<boolean> | boolean
import { useState } from 'preact/hooks';
import { html } from './html.js';
import { forms } from './store.js';
import { cardModel, submitBody } from './lib/cards.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');
const show = (v) => (Array.isArray(v) ? v.join(', ') : String(v === undefined || v === null ? '' : v));

function Choice({ f, set }) {
  const picked = Array.isArray(f.value) ? f.value : f.value ? [f.value] : [];
  const toggle = (o) => set(f.multi ? (picked.indexOf(o) >= 0 ? picked.filter((x) => x !== o) : picked.concat([o])) : o);
  return html`<div class="qc-opts" role=${f.multi ? 'group' : 'radiogroup'}>${f.options.map((o) => html`<label key=${o}
      class=${cx('qc-opt', picked.indexOf(o) >= 0 && 'is-on', !f.editable && 'is-off')}>
      <input type=${f.multi ? 'checkbox' : 'radio'} name=${'qc-' + f.name} value=${o} checked=${picked.indexOf(o) >= 0}
        disabled=${!f.editable} onChange=${() => toggle(o)} />
      <span>${o}</span>${f.recommended === o ? html`<span class="qc-rec">recommended</span>` : null}</label>`)}</div>`;
}

function Input({ f, set }) {
  if (f.type === 'choice') return html`<${Choice} f=${f} set=${set} />`;
  if (f.type === 'number') {
    return html`<input class="qc-in" type="number" name=${f.name} value=${show(f.value)} disabled=${!f.editable}
      onInput=${(e) => set(e.target.value)} />`;
  }
  if (f.type === 'ref') {
    return html`<input class="qc-in" type="text" name=${f.name} value=${show(f.value)} disabled=${!f.editable}
      placeholder=${f.kind ? f.kind + (f.multi ? 's, separated by commas' : '') : 'a reference'} onInput=${(e) => set(e.target.value)} />`;
  }
  return html`<textarea class="qc-in qc-text" name=${f.name} rows="3" value=${show(f.value)} disabled=${!f.editable}
    onInput=${(e) => set(e.target.value)}></textarea>`;
}

export function HumanCard({ task, item, thread, ctx }) {
  const id = task.id + ':' + item.key;
  const [busy, setBusy] = useState(false);
  const [refused, setRefused] = useState('');
  const edits = forms.get(id) || {};
  const model = cardModel(item, thread && thread.proposal, edits);
  if (!model) return null;
  const set = (name) => (v) => forms.set(id, Object.assign({}, forms.peek(id) || {}, { [name]: v }));
  const body = submitBody(model);
  const submit = async () => {
    if (!body || busy) return;
    setBusy(true); setRefused('');
    try {
      const r = await ctx.submitForm(item.key, body);
      if (r === true) forms.delete(id);
      else if (typeof r === 'string') setRefused(r);
    } finally { setBusy(false); }
  };
  return html`<section class=${cx('qc', model.submitted && 'is-submitted')} data-card=${item.key}>
    <div class="qc-goal">${model.goal}</div>
    ${model.fields.map((f) => html`<div key=${f.name} class=${cx('qc-f', f.error && 'has-error')} data-field=${f.name} data-type=${f.type}>
      <label class="qc-l">${f.label || f.name}${f.required ? html`<span class="qc-req" title="Required">*</span>` : null}
        ${f.prefilled ? html`<span class="qc-pre" title="The agent proposed this: edit it, then submit">proposed by the agent</span>` : null}</label>
      <${Input} f=${f} set=${set(f.name)} />
      ${f.error && model.open && edits[f.name] !== undefined ? html`<div class="qc-err">${f.error}</div>` : null}
    </div>`)}
    ${model.open ? html`<div class="qc-foot">
      <button type="button" class="qc-submit" disabled=${!body || busy} onClick=${submit}>Submit</button>
      ${refused ? html`<span class="qc-err">${refused}</span>` : null}</div>`
      : html`<div class="qc-done">Submitted</div>`}
  </section>`;
}
