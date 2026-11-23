// The form card of an open `role: human` item (docs/design/work-item-forms.md §3.4): its goal, then one input
// per field the person fills (text, choice, number, ref), a Submit that writes the REPORT. The agent's proposed
// conclusion prefills the free-text field; the person confirms it by submitting. 
//
// props: { task, item, thread, ctx }; ctx.submitForm(itemKey, body) => Promise<boolean> | boolean
import { useState } from 'preact/hooks';
import { html } from './html.js';
import { forms } from './store.js';
import { cardModel, submitBody } from './lib/cards.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');
const show = (v) => (Array.isArray(v) ? v.join(', ') : String(v === undefined || v === null ? '' : v));

// A choice: one clickable row per option (its note under it, the recommended one marked), then, when the field
// allows it, an Other row with a free-text input. A value outside the options is the Other text.
function Choice({ f, set }) {
  const [other, setOther] = useState(false);
  const picked = Array.isArray(f.value) ? f.value : f.value ? [f.value] : [];
  const offList = picked.filter((x) => f.options.indexOf(x) < 0);
  const otherOn = f.allow_other && (other || offList.length > 0);
  const notes = f.option_notes || {};
  const toggle = (o) => {
    if (f.multi) return set(picked.indexOf(o) >= 0 ? picked.filter((x) => x !== o) : picked.concat([o]));
    setOther(false); set(o);
  };
  const pickOther = () => { setOther(true); if (!f.multi) set(''); };
  const text = offList[0] || '';
  const setText = (t) => set(f.multi ? picked.filter((x) => f.options.indexOf(x) >= 0).concat(t ? [t] : []) : t);
  return html`<div class="qc-opts" role=${f.multi ? 'group' : 'radiogroup'}>${f.options.map((o) => html`<label key=${o}
      class=${cx('qc-opt', picked.indexOf(o) >= 0 && 'is-on', !f.editable && 'is-off')}>
      <input type=${f.multi ? 'checkbox' : 'radio'} name=${'qc-' + f.name} value=${o} checked=${picked.indexOf(o) >= 0}
        disabled=${!f.editable} onChange=${() => toggle(o)} />
      <span class="qc-ot"><span>${o}</span>${notes[o] ? html`<span class="qc-note">${notes[o]}</span>` : null}</span>${f.recommended === o ? html`<span class="qc-rec">recommended</span>` : null}</label>`)}
    ${f.allow_other ? html`<label class=${cx('qc-opt', 'qc-other', otherOn && 'is-on', !f.editable && 'is-off')}>
      <input type=${f.multi ? 'checkbox' : 'radio'} name=${'qc-' + f.name} value="__other__" checked=${otherOn}
        disabled=${!f.editable} onChange=${() => (otherOn && f.multi ? (setOther(false), setText('')) : pickOther())} />
      <span>Other</span>
      <input class="qc-in qc-other-in" type="text" name=${f.name + '_other'} value=${text} placeholder="your own answer"
        disabled=${!f.editable} onFocus=${() => { if (!otherOn) pickOther(); }} onInput=${(e) => { setOther(true); setText(e.target.value); }} />
    </label>` : null}</div>`;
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

// inThread: the card sits in the item's own thread (no [Discuss]); hideGoal: an enclosing card already shows the title.
// Only an open card is drawn: a submitted one is the enclosing card's `↳` output.
export function HumanCard({ task, item, thread, ctx, inThread = false, hideGoal = false }) {
  const id = task.id + ':' + item.key;
  const [busy, setBusy] = useState(false);
  const [refused, setRefused] = useState('');
  const edits = forms.get(id) || {};
  const model = cardModel(item, thread && thread.proposal, edits);
  if (!model || !model.open) return null;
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
  return html`<section class=${'qc'} data-card=${item.key}>
    ${hideGoal ? null : html`<div class="qc-goal">${model.goal}</div>`}
    ${model.fields.map((f) => html`<div key=${f.name} class=${cx('qc-f', f.error && 'has-error')} data-field=${f.name} data-type=${f.type}>
      <label class="qc-l">${f.label || f.name}${f.required ? html`<span class="qc-req" title="Required">*</span>` : null}
        ${f.prefilled ? html`<span class="qc-pre" title="The agent proposed this: edit it, then submit">proposed by the agent</span>` : null}</label>
      ${f.background ? html`<div class="qc-bg" data-bg=${f.name}>${f.background}</div>` : null}
      <${Input} f=${f} set=${set(f.name)} />
      ${f.error && model.open && edits[f.name] !== undefined ? html`<div class="qc-err">${f.error}</div>` : null}
    </div>`)}
    <div class=${cx('qc-f', 'qc-summary', !model.summary.value && model.summary.required && 'has-error')} data-field="summary" data-type="text">
      <label class="qc-l">${model.summary.required ? 'Your answer' : 'Add a note'}${model.summary.required ? html`<span class="qc-req" title="Required">*</span>` : null}
        ${model.summary.prefilled ? html`<span class="qc-pre" title="The agent proposed this: edit it, then submit">proposed by the agent</span>` : null}</label>
      <textarea class="qc-in qc-text" name="summary" rows="3" value=${show(model.summary.value)} disabled=${!model.summary.editable}
        placeholder=${model.summary.required ? '' : 'Optional: why, or anything the agent should know'}
        onInput=${(e) => set('summary')(e.target.value)}></textarea>
    </div>
    <div class="qc-foot">
      <button type="button" class="qc-submit" disabled=${!body || busy} onClick=${submit}>Submit</button>
      ${inThread ? null : html`<button type="button" class="qc-discuss" onClick=${() => ctx.openItem(item.key, { focus: true })}>Discuss</button>`}
      ${refused ? html`<span class="qc-err">${refused}</span>` : null}</div>
  </section>`;
}
