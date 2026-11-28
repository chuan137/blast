// The form card of an open `role: human` item (docs/design/work-item-forms.md §3.4): its goal, then one input
// per field the person fills (text, choice, number, ref), a Submit that writes the REPORT. The agent's proposed
// conclusion prefills the free-text field; the person confirms it by submitting.
//
// props: { task, item, thread, ctx }; ctx.submitForm(itemKey, body) => Promise<boolean | string> | boolean;
// ctx.dropItem(itemKey, reason) => Promise<boolean> (the card's Drop: "not now", the agent stops and waits)
import { useState } from 'preact/hooks';
import { html } from './html.js';
import { Icon } from './icons.js';
import { forms, expand } from './store.js';
import { cardModel, submitBody } from './lib/cards.js';
import { renderRich, renderInline } from './lib/index.js';

const raw = (markup) => ({ __html: markup });
const cx = (...parts) => parts.filter(Boolean).join(' ');
const show = (v) => (Array.isArray(v) ? v.join(', ') : String(v === undefined || v === null ? '' : v));

// A choice: one clickable row per option (its note under it, the recommended one marked), then, when the field
// allows it, an Other row with a free-text input. A value outside the options is the Other text.
function Choice({ f, set, disabled }) {
  const [other, setOther] = useState(false);
  const locked = disabled || !f.editable;
  const picked = Array.isArray(f.value) ? f.value : f.value ? [f.value] : [];
  const offList = picked.filter((x) => f.options.indexOf(x) < 0);
  const otherOn = f.allow_other && (other || offList.length > 0);
  const notes = f.option_notes || {};
  const toggle = (o) => {
    if (locked) return;
    if (f.multi) return set(picked.indexOf(o) >= 0 ? picked.filter((x) => x !== o) : picked.concat([o]));
    setOther(false); set(o);
  };
  const pickOther = () => { if (locked) return; setOther(true); if (!f.multi) set(''); };
  const text = offList[0] || '';
  const setText = (t) => set(f.multi ? picked.filter((x) => f.options.indexOf(x) >= 0).concat(t ? [t] : []) : t);
  return html`<div class="qc-opts" role=${f.multi ? 'group' : 'radiogroup'}>${f.options.map((o) => {
    const on = picked.indexOf(o) >= 0;
    return html`<label key=${o} class=${cx('qc-opt', on && 'is-on', locked && 'is-off')}>
      <input type=${f.multi ? 'checkbox' : 'radio'} name=${'qc-' + f.name} value=${o} checked=${on}
        disabled=${locked} onChange=${() => toggle(o)} />
      <span class=${cx('qc-mark', f.multi && 'is-multi')} aria-hidden="true"></span>
      <span class="qc-ot">
        <span class="qc-oh"><span class="qc-ov">${o}</span>${f.recommended === o ? html`<span class="qc-rec">recommended</span>` : null}</span>
        ${notes[o] ? html`<span class="qc-note" dangerouslySetInnerHTML=${raw(renderInline(notes[o]))}></span>` : null}
      </span></label>`;
  })}
    ${f.allow_other ? html`<label class=${cx('qc-opt', 'qc-other', otherOn && 'is-on', locked && 'is-off')}>
      <input type=${f.multi ? 'checkbox' : 'radio'} name=${'qc-' + f.name} value="__other__" checked=${otherOn}
        disabled=${locked} onChange=${() => (otherOn && f.multi ? (setOther(false), setText('')) : pickOther())} />
      <span class=${cx('qc-mark', f.multi && 'is-multi')} aria-hidden="true"></span>
      <span class="qc-other-l">Other</span>
      <input class="qc-in qc-other-in" type="text" name=${f.name + '_other'} value=${text}
        placeholder=${f.other_placeholder || 'your own answer'}
        disabled=${locked} onFocus=${() => { if (!otherOn) pickOther(); }} onInput=${(e) => { setOther(true); setText(e.target.value); }} />
    </label>` : null}</div>`;
}

function Input({ f, set, disabled }) {
  const locked = disabled || !f.editable;
  if (f.type === 'choice') return html`<${Choice} f=${f} set=${set} disabled=${disabled} />`;
  if (f.type === 'number') {
    return html`<input class="qc-in" type="number" name=${f.name} value=${show(f.value)} disabled=${locked}
      onInput=${(e) => set(e.target.value)} />`;
  }
  if (f.type === 'ref') {
    return html`<input class="qc-in" type="text" name=${f.name} value=${show(f.value)} disabled=${locked}
      placeholder=${f.kind ? f.kind + (f.multi ? 's, separated by commas' : '') : 'a reference'} onInput=${(e) => set(e.target.value)} />`;
  }
  return html`<textarea class="qc-in qc-text" name=${f.name} rows="3" value=${show(f.value)} disabled=${locked}
    onInput=${(e) => set(e.target.value)}></textarea>`;
}

// inThread: the card sits in the item's own thread (no [Discuss]); hideGoal: an enclosing card already shows the title.
// Only an open card is drawn: a submitted or dropped one transitions into the enclosing card's structured output.
export function HumanCard({ task, item, thread, ctx, inThread = false, hideGoal = false }) {
  const id = task.id + ':' + item.key;
  const [busyKind, setBusyKind] = useState('');   // '' | 'submit' | 'drop'
  const [dropping, setDropping] = useState(false);   // the Drop row (reason + confirm) is open
  const [reason, setReason] = useState('');
  const [refused, setRefused] = useState('');
  const busy = !!busyKind;
  const edits = forms.get(id) || {};
  const model = cardModel(item, thread && thread.proposal, edits);
  if (!model || !model.open) return null;
  const set = (name) => (v) => forms.set(id, Object.assign({}, forms.peek(id) || {}, { [name]: v }));
  const body = submitBody(model);
  const multiQ = model.fields.length > 1;
  const noteRows = model.summary.required || model.summary.prefilled || String(model.summary.value || '').indexOf('\n') >= 0 ? 3 : 1;
  const send = async (kind, payload) => {
    if (!payload || busy) return;
    setBusyKind(kind); setRefused('');
    try {
      const r = await ctx.submitForm(item.key, payload);
      if (r === true) { forms.delete(id); expand.delete('discuss:' + id); }
      else if (typeof r === 'string') setRefused(r);
    } finally { setBusyKind(''); }
  };
  const submit = () => send('submit', body);
  const drop = async () => {
    if (busy) return;
    setBusyKind('drop'); setRefused('');
    try {
      if (await ctx.dropItem(item.key, reason.trim()) === true) { forms.delete(id); expand.delete('discuss:' + id); }
    } finally { setBusyKind(''); }
  };
  const closeDrop = () => { setDropping(false); setReason(''); };
  const discuss = () => {
    expand.set('discuss:' + id, true);
    ctx.openItem(item.key, { focus: true });
  };
  return html`<section class=${cx('qc', busy && 'is-submitting')} data-card=${item.key} aria-busy=${busy ? 'true' : null}>
    ${hideGoal ? null : html`<div class="qc-goal">${model.goal}</div>`}
    ${model.fields.map((f, idx) => html`<div key=${f.name} class=${cx('qc-f', multiQ && 'is-step', f.error && 'has-error')} data-field=${f.name} data-type=${f.type}>
      <label class="qc-l">${multiQ ? html`<span class="qc-step">${idx + 1}</span>` : null}<span>${f.label || f.name}</span>${f.required ? html`<span class="qc-req" title="Required">*</span>` : null}
        ${f.prefilled ? html`<span class="qc-pre" title="The agent proposed this: edit it, then submit">proposed by the agent</span>` : null}</label>
      ${f.background ? html`<div class="qc-bg rich" data-bg=${f.name} dangerouslySetInnerHTML=${raw(renderRich(f.background))}></div>` : null}
      <${Input} f=${f} set=${set(f.name)} disabled=${busy} />
      ${f.error && model.open && edits[f.name] !== undefined ? html`<div class="qc-err">${f.error}</div>` : null}
    </div>`)}
    <div class=${cx('qc-f', 'qc-summary', !model.summary.required && 'is-optional', !model.summary.value && model.summary.required && 'has-error')} data-field="summary" data-type="text">
      <label class="qc-l">${model.summary.required ? 'Your answer' : 'Add a note'}${model.summary.required ? html`<span class="qc-req" title="Required">*</span>` : null}
        ${model.summary.prefilled ? html`<span class="qc-pre" title="The agent proposed this: edit it, then submit">proposed by the agent</span>` : null}</label>
      <textarea class=${cx('qc-in', noteRows > 1 ? 'qc-text' : 'qc-note-in')} name="summary" rows=${noteRows} value=${show(model.summary.value)}
        disabled=${busy || !model.summary.editable}
        placeholder=${model.summary.required ? 'Write your answer…' : 'Optional context or instructions for the agent…'}
        onInput=${(e) => set('summary')(e.target.value)}></textarea>
    </div>
    <div class="qc-foot">
      <button type="button" class=${cx('qc-submit', busyKind === 'submit' && 'is-busy')} disabled=${!body || busy} onClick=${submit}>
        ${busyKind === 'submit' ? html`<${Icon} name="dots" /><span>Submitting…</span>` : 'Submit'}</button>
      <button type="button" class=${cx('qc-drop', dropping && 'is-on')} data-act="drop" disabled=${busy} aria-expanded=${dropping ? 'true' : 'false'}
        title=${multiQ ? 'Not now: drop this card (all its questions); the agent stops and waits for you' : 'Not now: drop this question; the agent stops and waits for you'}
        onClick=${() => (dropping ? closeDrop() : setDropping(true))}>Drop</button>
      ${inThread ? null : html`<button type="button" class="qc-discuss" disabled=${busy} onClick=${discuss}>Discuss</button>`}
      ${busyKind === 'submit' ? html`<span class="qc-status">Recording your answer…</span>` : null}
      ${busyKind === 'drop' ? html`<span class="qc-status">Dropping…</span>` : null}
      ${refused ? html`<span class="qc-err">${refused}</span>` : null}</div>
    ${dropping ? html`<div class="qc-drop-row" data-drop-row="1">
      <input class="qc-in qc-drop-in" type="text" name="drop_reason" value=${reason} disabled=${busy} autofocus
        placeholder="Why drop it? (optional)"
        onInput=${(e) => setReason(e.target.value)}
        onKeyDown=${(e) => { if (e.key === 'Enter') { e.preventDefault(); drop(); } else if (e.key === 'Escape') closeDrop(); }} />
      <button type="button" class=${cx('qc-drop-go', busyKind === 'drop' && 'is-busy')} data-act="drop-confirm" disabled=${busy} onClick=${drop}>
        ${busyKind === 'drop' ? html`<${Icon} name="dots" /><span>Dropping…</span>` : 'Confirm drop'}</button>
    </div>` : null}
  </section>`;
}
