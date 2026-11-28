export const showVal = (v) => Array.isArray(v) ? v.join(', ') : typeof v === 'object' && v ? JSON.stringify(v) : String(v);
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
