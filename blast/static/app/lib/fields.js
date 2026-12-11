import { itemIO } from './item-io.js';
import { asField, legacyEntry, legacySummaryTarget, withLegacy } from './legacy-fields.js';
export const isFileValue = (v) => !!v && typeof v === 'object' && !Array.isArray(v) && v.type === 'file' && typeof v.value === 'string';
// A `type: role` field's value: pending {role}, or resolved {role, item, report, tree, ...the delegate's core fields}.
const isRoleValue = (v) => !!v && typeof v === 'object' && typeof v.role === 'string'
  && (Object.keys(v).length === 1 || (typeof v.item === 'string' && typeof v.report === 'string'));
const showRole = (v) => !v.item ? v.role + ' (pending)'
  : [v.item].concat(Object.keys(v).filter((k) => !['role', 'item', 'report', 'tree'].includes(k)).map((k) => showVal(v[k]))).join(' · ');
export const showVal = (v) => Array.isArray(v) ? v.map(showVal).join(', ') : isFileValue(v) ? v.value : isRoleValue(v) ? showRole(v) : typeof v === 'object' && v ? JSON.stringify(v) : String(v);
export const isEmpty = (v) => v === undefined || v === null || v === '' || (Array.isArray(v) && !v.length);
export const isLocked = (f) => f.locked !== undefined ? !!f.locked : f.fill === 'input' || f.fill === 'creator';
export const isShort = (v, limit = 40) => showVal(v).length <= limit && !showVal(v).includes('\n');

export function fieldKind(f) {
  const type = withLegacy(f).type;
  return type === 'choice' ? 'status' : type === 'ref' ? 'ref' : 'text';
}

const VALUE_TONES = { pass: 'pass', proceed: 'pass', yes: 'pass', fail: 'fail', rework: 'warn', stop: 'warn' };
const declared = (map, v) => map && Object.hasOwn(map, v) ? map[v] : undefined;
const halting = (g) => g.type && g.halt_on && g.halt_on.length ? g.halt_on.map((h) => String(h).toLowerCase()) : null;

// A choice value's tone: the schema's `tones`, else its `halt_on`, else what the value itself says.
export function tone(f, value) {
  if (fieldKind(f) !== 'status') return '';
  const g = withLegacy(f), v = showVal(value);
  const set = declared(g.tones, v);
  if (set !== undefined) return set;
  const halts = halting(g);
  if (halts) return halts.includes(v.toLowerCase()) ? (g.core ? 'fail' : 'warn') : 'pass';
  return declared(VALUE_TONES, v) || '';
}

// The tone of a result badge: only a `core` or `halt_on` choice is a result, and only a core one says "passed".
export function formTone(f, value) {
  const g = asField(f), v = showVal(value);
  if (!g.type) return declared(legacyEntry(g.name).outcome, v) || '';
  if (g.type !== 'choice' || !(g.core || halting(g))) return '';
  const t = tone(g, v);
  return !g.core && t === 'pass' && declared(g.tones, v) === undefined ? '' : t;
}

// Which result a timeline row shows first: 0 the core field, 1 a halting choice, null not a result.
const resultRank = (f) => !f.type ? legacyEntry(f.name).rank ?? null : f.type !== 'choice' ? null : f.core ? 0 : halting(f) ? 1 : null;

// A timeline row also marks a halting field's non-halting "go on" value as passed.
export function rowTone(f, value) {
  const g = asField(f), v = showVal(value);
  const t = formTone(g, v);
  if (t) return t;
  if (!g.type) return (legacyEntry(g.name).rowPass || []).includes(v) ? 'pass' : '';
  return halting(g) && tone(g, v) === 'pass' ? 'pass' : '';
}

// The item's filled result fields, core ones first: [{ f, value, rank }].
export function resultRows(item) {
  return fieldRows(item).map((r) => ({ ...r, rank: resultRank(r.f) })).filter((r) => r.rank !== null)
    .sort((a, b) => a.rank - b.rank);
}

export { showVal as formShowVal };

export function formRows({ fields, values }) {
  const schema = new Map(fields.map(f => [f.name, f]));
  return Object.entries(values).filter(([, value]) => !isEmpty(value))
    .map(([name, value]) => ({ f: schema.get(name) || { name }, value }));
}

export function fieldRows(item, input = false) {
  const io = itemIO(item);
  return formRows(input ? io.inputForm : io.outputForm);
}

export function isCompactField(f) {
  const g = withLegacy(f), kind = fieldKind(g);
  if (g.display === 'body') return false;
  return kind === 'status' || (kind === 'ref' && g.kind === 'pr')
    || (kind === 'text' && (!g.type || g.type === 'text') && ['compact', 'chip'].includes(g.display));
}

export const isBodyField = (f) => withLegacy(f).display === 'body';

// The name a field is labelled with: the field it summarizes, else its own.
export const fieldLabel = (f) => withLegacy(f).summary_of || f.name;
// `rows` without the fields that a filled summary stands in for.
export function dropSummarized(rows) {
  const targets = new Set(rows.map(({ f }) => withLegacy(f).summary_of).filter(Boolean));
  return rows.filter(({ f }) => !targets.has(f.name));
}
// Whether `f` has a summary elsewhere (so the panel opens its full value); `fields`: the item's schema.
export const isSummarized = (f, fields) => (fields || []).some((x) => withLegacy(x).summary_of === f.name)
  || (!f.type && legacySummaryTarget(f.name));

export function reportFieldRows(item, report) {
  return formRows(itemIO(item, report || null).outputForm);
}

// A synthesized answer summary should not repeat the fields it came from.
export function generatedSummary(rows, title, declined) {
  const text = String(title || '').trim();
  if (declined) return !text || /^declined(\s+to\s+answer)?\.?$/i.test(text);
  if (!rows.length) return false;
  const labels = rows.map(({ f, value }) => f.name + ': ' + showVal(value));
  return !text || text === labels[0] || text === showVal(rows[0].value)
    || text === labels.join(' · ') || text === labels.join('; ');
}
