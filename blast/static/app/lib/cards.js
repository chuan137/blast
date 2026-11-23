// The form card of a `role: human` work item (docs/design/work-item-forms.md §3.4): every open item a
// person fills is one card whose fields come from the item's form schema (4 field types: text, choice,
// number, ref). Pure functions of the server's item (`form.fields`, `form.values`) and the person's
// edits; the component (question-card.js) only draws the model and posts `submitBody`.

export const FIELD_TYPES = ['text', 'choice', 'number', 'ref'];

const isEmpty = (v) => v === undefined || v === null || v === '' || (Array.isArray(v) && !v.length);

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
  const fields = all.filter(function(f) { return f.fill === 'person' && !(f.locked && done); }).map(function(f) {
    const touched = Object.prototype.hasOwnProperty.call(edits, f.name);
    const base = initial(f);
    const value = done && !isEmpty(stored[f.name]) ? stored[f.name] : touched ? edits[f.name] : base;
    return Object.assign({}, f, { value: value, editable: !done && !f.locked, error: done ? '' : fieldError(f, value) });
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
// generated from the first answered text or choice field (the one line the board shows for the item).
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
