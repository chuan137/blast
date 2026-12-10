// The form card of a `role: human` work item (docs/design/work-item-forms.md §3.4): every open item a
// person fills is one card whose fields come from the item's form schema (field types: text, choice,
// number, ref; boolean fields make the card a checklist). Pure functions of the server's item (`form.fields`, `form.values`) and the person's
// edits; the component (question-card.js) only draws the model and posts `submitBody`.

import { isEmpty, isHumanInputField } from './fields.js';

export const FIELD_TYPES = ['text', 'choice', 'number', 'ref', 'boolean'];

// An item that takes a card: a human item with a form (a pure question has zero fields), still open (or
// submitted: shown read-only).
export function hasCard(item) {
  return !!(item && item.role === 'human' && item.form
    && item.state !== 'dropped' && item.stored !== 'staged');
}

export function cardOpen(item) { return hasCard(item) && item.state !== 'done'; }

function initial(f) {
  if (f.value !== undefined && f.value !== null) return f.value;
  if (f.type === 'choice') return f.multi ? [] : f.recommended || '';
  return f.multi ? [] : '';
}

// The card: { open, submitted, goal, fields: [{ ...field, value, error, editable }], summary: { value, prefilled,
// editable, required }, valid }. `edits` is what the person changed so far ({ name: value }, `summary` for the
// note box); untouched fields show the creator's value and the recommended option, and the note box the agent's
// proposed conclusion (`proposal`): a person confirms it by submitting, nothing is ever submitted for them.
// The note box is the REPORT's summary; it is required only when the card has no field to answer.
export function cardModel(item, proposal, edits) {
  if (!hasCard(item)) return null;
  edits = edits || {};
  const done = item.state === 'done', stored = (item.form && item.form.values) || {};
  const all = item.form.fields || [];
  const fields = all.filter(function(f) { return isHumanInputField(f) && !(f.locked && done); }).map(function(f) {
    let options = f.options ? f.options.slice() : [];
    let otherPlaceholder = '';
    if (f.type === 'choice' && f.allow_other && options.length > 1) {
      const notes = f.option_notes || {};
      const kept = [];
      options.forEach(function(o) {
        if (/^other$/i.test(String(o).trim()) && f.recommended !== o && (!done || stored[f.name] !== o)) {
          const n = String(notes[o] || '').replace(/\s+in\s+other\.?$/i, '').trim();
          if (n && !otherPlaceholder) otherPlaceholder = n;
        } else {
          kept.push(o);
        }
      });
      if (kept.length) options = kept;
    }
    const norm = f.type === 'choice' ? Object.assign({}, f, { options: options, other_placeholder: otherPlaceholder }) : f;
    const touched = Object.prototype.hasOwnProperty.call(edits, norm.name);
    const base = initial(norm);
    const value = done && !isEmpty(stored[norm.name]) ? stored[norm.name] : touched ? edits[norm.name] : base;
    return Object.assign({}, norm, { value: value, editable: !done && !norm.locked, error: done ? '' : fieldError(norm, value) });
  });
  const touched = Object.prototype.hasOwnProperty.call(edits, 'summary');
  const sv = touched ? edits.summary : done ? '' : proposal || '';
  const summary = { value: sv, editable: !done, prefilled: !done && !touched && !!proposal, required: !fields.length };
  const valid = fields.every(function(f) { return !f.error; }) && !(summary.required && !String(sv).trim());
  return { open: !done, submitted: done, goal: item.goal || item.title || item.key, fields: fields, summary: summary, valid: valid };
}

export function fieldError(f, v) {
  if (isEmpty(v)) return f.required ? 'Required' : '';
  const list = Array.isArray(v) ? v : [v];
  if (f.type === 'number' && list.some(function(x) { return x === '' || isNaN(Number(x)); })) return 'A number';
  if (f.type === 'choice' && !f.allow_other && list.some(function(x) { return (f.options || []).indexOf(x) === -1; })) return 'Pick one of the options';
  return '';
}

// A value as the form stores it: numbers are numbers, a multi ref is a list, empty optional fields are left out.
export function formValues(model) {
  const out = {};
  model.fields.forEach(function(f) {
    let v = f.value;
    if (isEmpty(v)) return;
    if (f.type === 'number') v = Array.isArray(v) ? v.map(Number) : Number(v);
    else if (f.type === 'ref' && f.multi && !Array.isArray(v)) v = String(v).split(/[\s,]+/).filter(Boolean);
    else if (typeof v === 'string') v = v.trim();
    if (!isEmpty(v)) out[f.name] = v;
  });
  return out;
}

// The body of POST /api/items/report, or null while the card is not valid. `summary` is the note box, else
// generated from the first answered text or choice field (the one line the board shows for the item; structured
// multi-field answers live in `form` and render via `humanAnswerParts`).
export function submitBody(model) {
  if (!model || !model.open || !model.valid) return null;
  const form = formValues(model);
  let summary = String(model.summary.value || '').trim();
  if (!summary) {
    const f = model.fields.find(function(x) { return (x.type === 'text' || x.type === 'choice') && typeof form[x.name] === 'string'; });
    summary = f ? (f.type === 'choice' ? f.name + ': ' : '') + form[f.name] : '';
  }
  if (!summary) summary = Object.keys(form).map(function(k) { return k + ': ' + [].concat(form[k]).join(', '); }).join('; ');
  if (!summary) return null;
  return { form: form, summary: summary };
}

// ---- Checklist cards (docs/design/buddy-ui.md §3.1): a card with boolean fields. A tick is stored at once
// (POST /api/items/check); the server writes the REPORT when the last required field is met.

const inputFields = function(item) { return ((item.form && item.form.fields) || []).filter(isHumanInputField); };

export function isChecklist(item) {
  return hasCard(item) && inputFields(item).some(function(f) { return f.type === 'boolean'; });
}

// A to-do's background (forms.todo_fields): notes in Markdown, a command as a fenced block or a line of inline
// code. The commands come out on their own so each gets a Copy button.
export function splitCommands(background) {
  const cmds = [];
  const notes = String(background || '')
    .replace(/```[\w-]*\n([\s\S]*?)\n?```/g, function(_, code) { cmds.push(code); return ''; })
    .split('\n')
    .filter(function(line) {
      const m = /^\s*`([^`]+)`\s*$/.exec(line);
      if (m) cmds.push(m[1]);
      return !m;
    }).join('\n').trim();
  return { notes: notes, cmds: cmds };
}

// { open, goal, rows: [{ name, label, notes, cmds, required, checked }], extras: [{ ...field, value, error,
// editable }], done, total, manual }. `ticks`: values sent but not yet read back; `edits`: typed, not sent.
// `manual`: nothing is required, so ticking never settles the card and it keeps a Submit.
export function checklistModel(item, edits, ticks) {
  if (!isChecklist(item)) return null;
  edits = edits || {};
  const stored = Object.assign({}, (item.form && item.form.values) || {}, ticks || {});
  const rows = [], extras = [];
  let required = false;
  inputFields(item).forEach(function(f) {
    if (f.required) required = true;
    if (f.type === 'boolean') {
      const bg = splitCommands(f.background);
      rows.push({ name: f.name, label: f.label || f.name, notes: bg.notes, cmds: bg.cmds, required: !!f.required,
        checked: (stored[f.name] !== undefined ? stored[f.name] : f.value) === true });
      return;
    }
    const value = Object.prototype.hasOwnProperty.call(edits, f.name) ? edits[f.name]
      : !isEmpty(stored[f.name]) ? stored[f.name] : f.value !== undefined && f.value !== null ? f.value : '';
    extras.push(Object.assign({}, f, { value: value, editable: item.state !== 'done' && !f.locked, error: fieldError(f, value) }));
  });
  return { open: item.state !== 'done', goal: item.goal || item.title || item.key, rows: rows, extras: extras,
    done: rows.filter(function(r) { return r.checked; }).length, total: rows.length, manual: !required };
}

// The Submit body of a `manual` checklist, or null when nothing is ticked or filled or a value is invalid
export function checklistSubmitBody(model) {
  if (!model || !model.open || model.extras.some(function(f) { return f.error; })) return null;
  const form = formValues({ fields: model.extras });
  model.rows.forEach(function(r) { if (r.checked) form[r.name] = true; });
  if (!Object.keys(form).length) return null;
  const first = model.rows.find(function(r) { return r.checked; });
  return { form: form, summary: model.done + '/' + model.total + ' to-dos done' + (first ? ': ' + first.label : '') };
}

// A decision card one click settles: its only input is a single-pick choice
export function quickChoice(model) {
  const f = model && model.fields.length === 1 ? model.fields[0] : null;
  return f && f.type === 'choice' && !f.multi && f.editable ? f : null;
}
