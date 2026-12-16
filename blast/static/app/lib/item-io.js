// Canonical item projection. Keep decoding old dashboard snapshots at this boundary.
import { legacyAsksPerson } from './legacy-fields.js';

export const itemHeadline = item => item.headline || item.title || item.key;
// The flow compiler supplies "Review group <key>" when the group has no descriptive title.
export function groupHeadline(item, steps) {
  const title = itemHeadline(item);
  if (title !== item.key && title !== 'Review group ' + item.key) return title;
  const work = steps.filter(step => step.key !== item.review.reviewer);
  const names = [...new Set(work.map(itemHeadline).filter(name => name && name !== item.key))];
  if (!names.length) return 'Review group';
  const summary = names.slice(0, 2).join(' · ');
  return (summary.length > 110 ? summary.slice(0, 109).trimEnd() + '…' : summary)
    + (names.length > 2 ? ' +' + (names.length - 2) : '');
}

export const hasForm = item => item.has_form ?? !!(item.output_form || item.form);

const present = (v) => v != null && v !== '' && (!Array.isArray(v) || !!v.length);

function legacyForms(item) {
  const { fields = [], values = {} } = item.form || {};
  const inputs = [], outputs = [], locked = {};
  for (const f of fields) {
    const answer = item.role === 'human' && !f.locked &&
      (f.type ? ['person', 'input'].includes(f.fill) : legacyAsksPerson(f));
    if (!answer && ((item.role === 'human' && !f.type && !f.fill) || (f.locked ?? ['input', 'creator'].includes(f.fill)))) {
      inputs.push(f);
      locked[f.name] = present(f.value) ? f.value : values[f.name];
    } else {
      outputs.push(answer ? { ...f, fill: 'output' } : f);
    }
  }
  return [{ fields: inputs, values: locked }, { fields: outputs, values }];
}

export function itemIO(item, report) {
  const [input, output] = item.input_form || item.output_form
    ? [item.input_form || {}, item.output_form || {}] : legacyForms(item);
  const fields = input.fields || [], inputNames = new Set(fields.map(f => f.name));
  const values = report === undefined ? output.values : report?.form;
  // Old reports also echoed the creator's locked values. A configured role can occur on both sides.
  for (const f of output.fields || []) inputNames.delete(f.name);
  const headline = itemHeadline(item);
  const inputPrompt = item.input_prompt ?? [headline, item.goal, (item.constraints || []).map(c => '- ' + c).join('\n')]
    .filter(Boolean).join('\n\n');
  return {
    headline, inputPrompt, refs: item.refs || [], after: item.after || [],
    // Delegate selections (e.g. review=reviewer) configure output fields, not input data.
    inputForm: { fields, values: Object.fromEntries(Object.entries(input.values || {}).filter(([name]) => inputNames.has(name))) },
    outputForm: { fields: output.fields || [], values: Object.fromEntries(
      Object.entries(values || {}).filter(([name]) => !inputNames.has(name))) },
    output: report === undefined ? (item.output || { title: item.result, declined: item.declined, git: item.git })
      : { ...report?.summary, refs: report?.refs, declined: report?.declined, git: report?.git },
    editable: item.role === 'human' && hasForm(item) &&
      !['done', 'dropped', 'staged'].includes(item.state) && item.stored !== 'staged',
  };
}
