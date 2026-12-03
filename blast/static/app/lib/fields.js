export const isFileValue = (v) => !!v && typeof v === 'object' && !Array.isArray(v) && v.type === 'file' && typeof v.value === 'string';
// A `type: role` field's value: pending {role}, or resolved {role, item, report, tree, ...the delegate's core fields}.
const isRoleValue = (v) => !!v && typeof v === 'object' && typeof v.role === 'string'
  && (Object.keys(v).length === 1 || (typeof v.item === 'string' && typeof v.report === 'string'));
const showRole = (v) => !v.item ? v.role + ' (pending)'
  : [v.item].concat(Object.keys(v).filter((k) => !['role', 'item', 'report', 'tree'].includes(k)).map((k) => showVal(v[k]))).join(' · ');
export const showVal = (v) => Array.isArray(v) ? v.map(showVal).join(', ') : isFileValue(v) ? v.value : isRoleValue(v) ? showRole(v) : typeof v === 'object' && v ? JSON.stringify(v) : String(v);
export const isEmpty = (v) => v === undefined || v === null || v === '' || (Array.isArray(v) && !v.length);
export const isLocked = (f) => f.locked !== undefined ? !!f.locked : f.fill === 'creator';
export const isShort = (v, limit = 40) => showVal(v).length <= limit && !showVal(v).includes('\n');

export function fieldKind(f) {
  const name = typeof f === 'string' ? f : f.name;
  const type = typeof f === 'string' ? '' : f.type;
  if (type === 'choice' || (!type && ['verdict', 'recommendation', 'changed_mind'].includes(name))) return 'status';
  if (type === 'ref' || (!type && name === 'pr')) return 'ref';
  return 'text';
}

export function tone(f, value) {
  if (fieldKind(f) !== 'status') return '';
  const name = typeof f === 'string' ? f : f.name;
  const v = showVal(value);
  if (name === 'changed_mind') return v === 'yes' ? 'warn' : '';
  return { pass: 'pass', proceed: 'pass', yes: 'pass', fail: 'fail', rework: 'warn', stop: 'warn' }[v] || '';
}

// Keep the existing outcome-icon contract while callers migrate to field rendering.
export function formTone(k, v) {
  if (k === 'verdict') return v === 'pass' ? 'pass' : v === 'fail' ? 'fail' : '';
  if (k === 'recommendation') return v === 'stop' || v === 'rework' ? 'warn' : '';
  return '';
}

export { showVal as formShowVal };

export function fieldRows(item, input = false) {
  const form = item.form || {}, values = form.values || {}, fields = form.fields || [];
  if (input) {
    return fields.filter(isLocked).map((f) => ({
      f, value: !isEmpty(f.value) ? f.value : values[f.name],
    })).filter(({ value }) => !isEmpty(value));
  }
  const schema = new Map(fields.map((f) => [f.name, f]));
  return Object.entries(values).map(([name, value]) => ({
    f: schema.get(name) || { name }, value,
  })).filter(({ f, value }) => !isLocked(f) && !isEmpty(value));
}

export function isCompactField(f) {
  const kind = fieldKind(f);
  return kind === 'status' || (kind === 'ref' && (f.kind === 'pr' || (!f.kind && f.name === 'pr')))
    || (kind === 'text' && (!f.type || f.type === 'text') && ['stance', 'decision', 'tests', 'test_stats'].includes(f.name));
}

export const isBodyField = (f) => f.name === 'findings';
export const isOutputField = (f) => !isBodyField(f) && !['recommendation', 'scope'].includes(f.name);

export function reportFieldRows(item, report) {
  return fieldRows({ form: { ...item.form, values: report && report.form || {} } });
}
