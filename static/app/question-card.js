// The form card of an open `role: human` item (docs/design/work-item-forms.md §3.4): its goal, then one input
// per field the person fills (text, choice, number, ref), a Submit that writes the REPORT. The agent's proposed
// conclusion prefills the free-text field; the person confirms it by submitting.
//
// props: { task, item, thread, ctx }; ctx.submitForm(itemKey, body) => Promise<boolean | string> | boolean;
// ctx.dropItem(itemKey, reason) => Promise<boolean> (the card's Drop: "not now", the agent stops and waits);
// ctx.checkItem(itemKey, patch, taskId) => Promise<{ok, settled, error, refreshed}> (a checklist tick)
//
// ctx.uploadRef(taskId, file) => Promise<{path} | {error}> (the 📎 button of a file ref field)
//
// A card with boolean fields is a checklist (each tick is stored at once); a card whose only input is one
// single-pick choice submits on the click.
import { useRef, useState } from 'preact/hooks';
import { html } from './html.js';
import { Icon } from './icons.js';
import { forms, expand, ticks, uploads } from './store.js';
import { cardModel, submitBody, isChecklist, checklistModel, checklistSubmitBody, quickChoice, formValues } from './lib/cards.js';
import { renderRich, renderInline } from './lib/index.js';

const raw = (markup) => ({ __html: markup });
const cx = (...parts) => parts.filter(Boolean).join(' ');
const show = (v) => (Array.isArray(v) ? v.join(', ') : String(v === undefined || v === null ? '' : v));

// A choice: one clickable row per option (its note under it, the recommended one marked), then, when the field
// allows it, an Other row with a free-text input. A value outside the options is the Other text.
function Choice({ f, set, disabled, onPick }) {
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
        disabled=${locked} onChange=${() => toggle(o)} onClick=${onPick && !locked ? () => onPick(o) : null} />
      <span class=${cx('qc-mark', f.multi && 'is-multi')} aria-hidden="true"></span>
      <span class="qc-ot">
        <span class="qc-oh"><span class="qc-ov">${o}</span>${f.recommended === o ? html`<span class="qc-rec">推荐</span>` : null}</span>
        ${notes[o] ? html`<span class="qc-note" dangerouslySetInnerHTML=${raw(renderInline(notes[o]))}></span>` : null}
      </span></label>`;
  })}
    ${f.allow_other ? html`<label class=${cx('qc-opt', 'qc-other', otherOn && 'is-on', locked && 'is-off')}>
      <input type=${f.multi ? 'checkbox' : 'radio'} name=${'qc-' + f.name} value="__other__" checked=${otherOn}
        disabled=${locked} onChange=${() => (otherOn && f.multi ? (setOther(false), setText('')) : pickOther())} />
      <span class=${cx('qc-mark', f.multi && 'is-multi')} aria-hidden="true"></span>
      <span class="qc-other-l">其他</span>
      <input class="qc-in qc-other-in" type="text" name=${f.name + '_other'} value=${text}
        placeholder=${f.other_placeholder || '自定义回答'}
        disabled=${locked} onFocus=${() => { if (!otherOn) pickOther(); }} onInput=${(e) => { setOther(true); setText(e.target.value); }} />
    </label>` : null}</div>`;
}

// The fields of card `id` with a file on its way: the card sends nothing until it has arrived.
const uploading = (id) => (uploads.get(id) || []).length > 0;
const markUpload = (id, name, on) => {
  const rest = (uploads.peek(id) || []).filter((x) => x !== name);
  uploads.set(id, on ? rest.concat([name]) : rest);
};

// A ref field that names a file: the text input, and 📎 to upload one and fill in its path. What is in the box
// when the upload ends wins over what was there when it began (a multi field appends to it).
// onUploaded(name): the upload is over, whether it filled the field or not.
function FileRef({ f, set, disabled, upload, onUploaded, children }) {
  const picker = useRef(null);
  const value = useRef(f.value);
  value.current = f.value;
  const [error, setError] = useState('');
  const busy = (uploads.get(upload.id) || []).indexOf(f.name) >= 0;
  const locked = disabled || !f.editable;
  const pickFile = async (e) => {
    e.stopPropagation();   // a checklist field commits on `change`: picking a file is not leaving the box
    const file = e.target.files && e.target.files[0];
    e.target.value = '';   // the same file can be picked again
    if (!file || busy) return;
    setError(''); markUpload(upload.id, f.name, true);
    let r;
    try { r = await upload.send(file); }
    catch (err) { r = { error: String((err && err.message) || err) }; }
    if (r && r.path) {
      const edits = forms.peek(upload.id) || {};
      const now = Object.prototype.hasOwnProperty.call(edits, f.name) ? edits[f.name] : value.current;
      const kept = Array.isArray(now) ? now : String(now || '').split(/[\s,]+/).filter(Boolean);
      set(f.multi ? kept.concat([r.path]) : r.path);
    } else setError((r && r.error) || 'Upload failed');
    markUpload(upload.id, f.name, false);
    if (onUploaded) onUploaded(f.name);
  };
  return html`<div class="qc-file">
    <div class="qc-file-row">${children}
      <button type="button" class="qc-attach" data-act="attach" aria-label=${'上传文件：' + (f.label || f.name)} title="上传文件"
        disabled=${locked || busy} onMouseDown=${(e) => e.preventDefault()} onClick=${() => picker.current.click()}>
        ${busy ? html`<${Icon} name="dots" />` : '📎'}</button>
      <input ref=${picker} type="file" hidden disabled=${locked || busy} onChange=${pickFile} /></div>
    ${error ? html`<div class="qc-err" role="alert">${error}</div>` : null}</div>`;
}

function Input({ f, set, disabled, onPick, upload, onUploaded }) {
  const locked = disabled || !f.editable;
  if (f.type === 'choice') return html`<${Choice} f=${f} set=${set} disabled=${disabled} onPick=${onPick} />`;
  if (f.type === 'number') {
    return html`<input class="qc-in" type="number" name=${f.name} value=${show(f.value)} disabled=${locked}
      onInput=${(e) => set(e.target.value)} />`;
  }
  if (f.type === 'ref') {
    const box = html`<input class="qc-in" type="text" name=${f.name} value=${show(f.value)} disabled=${locked}
      placeholder=${f.kind ? f.kind + (f.multi ? 's, separated by commas' : '') : 'a reference'} onInput=${(e) => set(e.target.value)} />`;
    if (!upload || (f.kind && f.kind !== 'file')) return box;
    return html`<${FileRef} f=${f} set=${set} disabled=${disabled} upload=${upload} onUploaded=${onUploaded}>${box}<//>`;
  }
  return html`<textarea class="qc-in qc-text" name=${f.name} rows="3" value=${show(f.value)} disabled=${locked}
    onInput=${(e) => set(e.target.value)}></textarea>`;
}

const uploadFor = (ctx, task, id) => (ctx.uploadRef ? { id: id, send: (file) => ctx.uploadRef(task.id, file) } : null);

// Send a tick: shown at once, taken back when the server refuses it. The sends of one item go one at a time, in
// click order (card and inbox alike), so the last click is the value stored. Resolves {ok, settled, error}.
const sending = new Map();   // item id -> the end of its last send
const latest = new Map();    // item id + field -> the send that owns its shown value
let sends = 0;
export async function applyCheck(id, patch, send, onSettled) {
  const mine = ++sends;
  Object.keys(patch).forEach((k) => latest.set(id + ':' + k, mine));
  ticks.set(id, Object.assign({}, ticks.peek(id) || {}, patch));
  const sent = (sending.get(id) || Promise.resolve()).then(() => send(patch))
    .catch((e) => ({ ok: false, error: String((e && e.message) || e) }));
  sending.set(id, sent);
  const r = await sent;
  if (r && r.ok) {
    if (r.settled && onSettled) onSettled();
    await r.refreshed;   // the board now holds the value: only then does the local copy go
  }
  const left = Object.assign({}, ticks.peek(id) || {});
  Object.keys(patch).forEach((k) => { if (latest.get(id + ':' + k) === mine) delete left[k]; });
  ticks.set(id, Object.keys(left).length ? left : null);
  return r || { ok: false, error: 'Failed' };
}

// The Drop button and its reason row, and [Discuss]: the same on both card shapes
function useDrop(id, item, ctx, setRefused) {
  const [dropping, setDropping] = useState(false);
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const drop = async () => {
    if (busy) return;
    setBusy(true); setRefused('');
    try {
      if (await ctx.dropItem(item.key, reason.trim()) === true) { forms.delete(id); expand.delete('discuss:' + id); }
    } finally { setBusy(false); }
  };
  const close = () => { setDropping(false); setReason(''); };
  const discuss = () => {
    expand.set('discuss:' + id, true);
    ctx.openItem(item.key, { focus: true });
  };
  return { dropping, reason, setReason, busy, drop, close, discuss, toggle: () => (dropping ? close() : setDropping(true)) };
}

function DropButton({ d, disabled, multi }) {
  return html`<button type="button" class=${cx('qc-drop', d.dropping && 'is-on')} data-act="drop" disabled=${disabled} aria-expanded=${d.dropping ? 'true' : 'false'}
    title=${multi ? 'Not now: drop this card (all its questions); the agent stops and waits for you' : 'Not now: drop this question; the agent stops and waits for you'}
    onClick=${d.toggle}>放弃</button>`;
}

function DropRow({ d, disabled }) {
  if (!d.dropping) return null;
  return html`<div class="qc-drop-row" data-drop-row="1">
    <input class="qc-in qc-drop-in" type="text" name="drop_reason" value=${d.reason} disabled=${disabled} autofocus
      placeholder="放弃原因（选填）"
      onInput=${(e) => d.setReason(e.target.value)}
      onKeyDown=${(e) => { if (e.key === 'Enter') { e.preventDefault(); d.drop(); } else if (e.key === 'Escape') d.close(); }} />
    <button type="button" class=${cx('qc-drop-go', d.busy && 'is-busy')} data-act="drop-confirm" disabled=${disabled} onClick=${d.drop}>
      ${d.busy ? html`<${Icon} name="dots" /><span>正在放弃…</span>` : '确认放弃'}</button>
  </div>`;
}

export function Commands({ cmds, ctx }) {
  return (cmds || []).map((c, i) => html`<span key=${i} class="qc-cmd"><code>${c}</code>
    <button type="button" data-act="copy" title="复制命令" onClick=${(e) => { e.preventDefault(); e.stopPropagation(); ctx.copyText(c); }}>复制</button></span>`);
}

// inThread: the card sits in the item's own thread (no [Discuss]); hideGoal: an enclosing card already shows the title.
// Only an open card is drawn: a submitted or dropped one transitions into the enclosing card's structured output.
export function HumanCard(props) {
  const Card = isChecklist(props.item) ? ChecklistCard : QuestionCard;
  return html`<${Card} ...${props} />`;
}

function ChecklistCard({ task, item, ctx, inThread = false, hideGoal = false, inputs = null }) {
  const id = task.id + ':' + item.key;
  const [refused, setRefused] = useState('');
  const [settled, setSettled] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const d = useDrop(id, item, ctx, setRefused);
  const sendingFile = uploading(id);
  const busy = submitting || d.busy;
  const edits = forms.get(id) || {};
  const model = checklistModel(item, edits, ticks.get(id));
  if (!model || !model.open) return null;
  const check = async (patch) => {
    setRefused('');
    const r = await applyCheck(id, patch, (p) => ctx.checkItem(item.key, p, task.id), () => setSettled(true));
    if (!r.ok) setRefused(r.error || 'Failed');
    return r.ok;
  };
  const set = (name) => (v) => forms.set(id, Object.assign({}, forms.peek(id) || {}, { [name]: v }));
  // a typed value is sent when the box is left (a native change event); an invalid one stays in the box
  const commit = async (name) => {
    if ((uploads.peek(id) || []).indexOf(name) >= 0) return;   // committed when the upload is over
    const cur = forms.peek(id) || {};
    if (!Object.prototype.hasOwnProperty.call(cur, name)) return;
    const f = checklistModel(item, cur, ticks.peek(id)).extras.find((x) => x.name === name);
    if (f.error && f.error !== 'Required') return;
    const sent = cur[name], value = formValues({ fields: [f] })[name];
    if (!await check({ [name]: value === undefined ? '' : value })) return;
    const left = Object.assign({}, forms.peek(id) || {});
    if (left[name] === sent) { delete left[name]; forms.set(id, left); }
  };
  const body = model.manual ? checklistSubmitBody(model) : null;
  const submit = async () => {
    if (!body || busy || (uploads.peek(id) || []).length) return;
    setSubmitting(true); setRefused('');
    try {
      const r = await ctx.submitForm(item.key, body);
      if (r === true) forms.delete(id);
      else if (typeof r === 'string') setRefused(r);
    } finally { setSubmitting(false); }
  };
  return html`<section class=${cx('qc', 'qc-list', settled && 'is-settled')} data-card=${item.key}>
    ${hideGoal ? null : html`<div class="qc-goal" dangerouslySetInnerHTML=${raw(renderRich(model.goal))}></div>`}
    ${inputs}
    <div class="qc-progress" data-progress>${model.done}/${model.total}</div>
    ${model.rows.map((r) => html`<div key=${r.name} class=${cx('qc-check', r.checked && 'is-on')} data-field=${r.name} data-type="boolean">
      <label class="qc-check-l"><input type="checkbox" name=${r.name} checked=${r.checked} disabled=${busy || settled || sendingFile}
        onChange=${(e) => check({ [r.name]: e.target.checked })} />
        <span class="qc-check-t">${r.label}</span>${r.required ? null : html`<span class="qc-pre">选填</span>`}</label>
      ${r.notes ? html`<div class="qc-bg rich" dangerouslySetInnerHTML=${raw(renderRich(r.notes))}></div>` : null}
      <${Commands} cmds=${r.cmds} ctx=${ctx} />
    </div>`)}
    ${model.extras.map((f) => html`<div key=${f.name} class=${cx('qc-f', f.error && edits[f.name] !== undefined && 'has-error')} data-field=${f.name} data-type=${f.type}
        onChange=${() => commit(f.name)}>
      <label class="qc-l"><span>${f.label || f.name}</span>${f.required ? html`<span class="qc-req" title="Required">*</span>` : null}</label>
      ${f.background ? html`<div class="qc-bg rich" dangerouslySetInnerHTML=${raw(renderRich(f.background))}></div>` : null}
      <${Input} f=${f} set=${set(f.name)} disabled=${busy || settled}
        upload=${uploadFor(ctx, task, id)} onUploaded=${commit} />
      ${f.error && edits[f.name] !== undefined ? html`<div class="qc-err">${f.error}</div>` : null}
    </div>`)}
    <div class="qc-foot">
      ${model.manual ? html`<button type="button" class="qc-submit" disabled=${!body || busy || sendingFile} onClick=${submit}>提交</button>` : null}
      <${DropButton} d=${d} disabled=${busy} multi=${model.total > 1} />
      ${inThread ? null : html`<button type="button" class="qc-discuss" disabled=${busy} onClick=${d.discuss}>讨论</button>`}
      ${settled ? html`<span class="qc-status">全部完成</span>` : null}
      ${refused ? html`<span class="qc-err">${refused}</span>` : null}</div>
    <${DropRow} d=${d} disabled=${busy} />
  </section>`;
}

function QuestionCard({ task, item, thread, ctx, inThread = false, hideGoal = false, inputs = null }) {
  const id = task.id + ':' + item.key;
  const [submitting, setSubmitting] = useState(false);
  const [noteOpen, setNoteOpen] = useState(false);
  const [refused, setRefused] = useState('');
  const d = useDrop(id, item, ctx, setRefused);
  const sendingFile = uploading(id);
  const busy = submitting || d.busy;
  const edits = forms.get(id) || {};
  const model = cardModel(item, thread && thread.proposal, edits);
  if (!model || !model.open) return null;
  const set = (name) => (v) => forms.set(id, Object.assign({}, forms.peek(id) || {}, { [name]: v }));
  const body = submitBody(model);
  const multiQ = model.fields.length > 1;
  const quick = quickChoice(model);
  const showNote = !quick || noteOpen || !!model.summary.value;
  const noteRows = model.summary.required || model.summary.prefilled || String(model.summary.value || '').indexOf('\n') >= 0 ? 3 : 1;
  const send = async (payload) => {
    if (!payload || busy || (uploads.peek(id) || []).length) return;
    setSubmitting(true); setRefused('');
    try {
      const r = await ctx.submitForm(item.key, payload);
      if (r === true) { forms.delete(id); expand.delete('discuss:' + id); }
      else if (typeof r === 'string') setRefused(r);
    } finally { setSubmitting(false); }
  };
  const submit = () => send(body);
  // one click on an option: the note is what the person typed, never the agent's untouched proposal
  const pick = (o) => {
    const mine = forms.peek(id) || {};
    send(submitBody(cardModel(item, '', Object.assign({}, mine, { [quick.name]: o }))));
  };
  return html`<section class=${cx('qc', busy && 'is-submitting')} data-card=${item.key} aria-busy=${busy ? 'true' : null}>
    ${hideGoal ? null : html`<div class="qc-goal" dangerouslySetInnerHTML=${raw(renderRich(model.goal))}></div>`}
    ${inputs}
    ${model.fields.map((f, idx) => html`<div key=${f.name} class=${cx('qc-f', multiQ && 'is-step', f.error && 'has-error')} data-field=${f.name} data-type=${f.type}>
      <label class="qc-l">${multiQ ? html`<span class="qc-step">${idx + 1}</span>` : null}<span>${f.label || f.name}</span>${f.required ? html`<span class="qc-req" title="Required">*</span>` : null}
        ${f.prefilled ? html`<span class="qc-pre" title="可修改助手建议后提交">助手建议</span>` : null}</label>
      ${f.background ? html`<div class="qc-bg rich" data-bg=${f.name} dangerouslySetInnerHTML=${raw(renderRich(f.background))}></div>` : null}
      <${Input} f=${f} set=${set(f.name)} disabled=${busy} onPick=${quick ? pick : null} upload=${uploadFor(ctx, task, id)} />
      ${f.error && model.open && edits[f.name] !== undefined ? html`<div class="qc-err">${f.error}</div>` : null}
    </div>`)}
    ${showNote ? html`<div class=${cx('qc-f', 'qc-summary', !model.summary.required && 'is-optional', !model.summary.value && model.summary.required && 'has-error')} data-field="summary" data-type="text">
        <label class="qc-l">${model.summary.required ? '你的答复' : '添加备注'}${model.summary.required ? html`<span class="qc-req" title="Required">*</span>` : null}
          ${model.summary.prefilled ? html`<span class="qc-pre" title="可修改助手建议后提交">助手建议</span>` : null}</label>
        <textarea class=${cx('qc-in', noteRows > 1 ? 'qc-text' : 'qc-note-in')} name="summary" rows=${noteRows} value=${show(model.summary.value)}
          disabled=${busy || !model.summary.editable}
          placeholder=${model.summary.required ? '填写答复…' : '可补充背景或指示…'}
          onInput=${(e) => set('summary')(e.target.value)}></textarea>
      </div>`
      : html`<button type="button" class="qc-addnote" data-act="add-note" onClick=${() => setNoteOpen(true)}>添加备注</button>`}
    <div class="qc-foot">
      <button type="button" class=${cx('qc-submit', submitting && 'is-busy')} disabled=${!body || busy || sendingFile} onClick=${submit}>
        ${submitting ? html`<${Icon} name="dots" /><span>正在提交…</span>` : '提交'}</button>
      <${DropButton} d=${d} disabled=${busy} multi=${multiQ} />
      ${inThread ? null : html`<button type="button" class="qc-discuss" disabled=${busy} onClick=${d.discuss}>讨论</button>`}
      ${submitting ? html`<span class="qc-status">正在保存答复…</span>` : null}
      ${d.busy ? html`<span class="qc-status">正在放弃…</span>` : null}
      ${refused ? html`<span class="qc-err">${refused}</span>` : null}</div>
    <${DropRow} d=${d} disabled=${busy} />
  </section>`;
}
