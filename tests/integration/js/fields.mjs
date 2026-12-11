import assert from 'node:assert/strict';
const { rowTone, resultRows, fieldLabel, isBodyField, showVal, isEmpty, isLocked, isShort, fieldKind, tone, formTone, fieldRows, isCompactField } = await import(process.env.STATIC + '/app/lib/fields.js');

assert.equal(showVal(['a', 'b']), 'a, b');
assert.equal(showVal({ path: 'a.py' }), '{"path":"a.py"}');
for (const value of [undefined, null, '', []]) assert.ok(isEmpty(value));
for (const value of [0, false, ['a']]) assert.ok(!isEmpty(value));
assert.ok(isLocked({ fill: 'creator' }));
assert.ok(!isLocked({ fill: 'creator', locked: false }));
assert.ok(isLocked({ fill: 'agent', locked: true }));
assert.ok(isShort('a'.repeat(40)) && !isShort('a'.repeat(41)));
assert.ok(isShort('a'.repeat(60), 60) && !isShort('a\nb', 60));
assert.equal(fieldKind({ name: 'custom', type: 'choice' }), 'status');
assert.equal(fieldKind({ name: 'files', type: 'ref' }), 'ref');
assert.equal(fieldKind({ name: 'verdict', type: 'text' }), 'text');
assert.equal(tone({ name: 'custom', type: 'choice' }, 'proceed'), 'pass');
assert.equal(tone('verdict', 'fail'), 'fail');
assert.equal(tone('recommendation', 'rework'), 'warn');
assert.equal(tone('changed_mind', 'yes'), 'warn');
assert.equal(tone('changed_mind', 'no'), '');
assert.equal(tone({ name: 'findings', type: 'text' }, 'pass'), '');
assert.equal(formTone('recommendation', 'proceed'), '');
const item = { form: { fields: [
  { name: 'topic', fill: 'creator', value: false },
  { name: 'lang', locked: true, value: '' },
  { name: 'count', fill: 'creator', locked: false },
], values: { topic: 'Do not replace a false prefill', lang: 'en', count: 0, findings: '', omitted: [] } } };
assert.deepEqual(fieldRows(item, true).map(({ f, value }) => [f.name, value]), [['topic', false], ['lang', 'en']]);
assert.deepEqual(fieldRows(item).map(({ f, value }) => [f.name, value]), [['count', 0]]);
assert.ok(isCompactField({ name: 'pr', type: 'ref', kind: 'pr' }));
assert.ok(!isCompactField({ name: 'files', type: 'ref', kind: 'file' }));
assert.ok(!isCompactField({ name: 'stance', type: 'number' }));
// schema attributes drive the display, whatever the field is called
const gate = { name: 'gate', type: 'choice', core: true, halt_on: ['no'] };
const risk = { name: 'risk', type: 'choice', halt_on: ['High'] };
assert.deepEqual([tone(gate, 'no'), tone(gate, 'yes'), tone(risk, 'high'), tone(risk, 'low')], ['fail', 'pass', 'warn', 'pass']);
assert.equal(tone({ ...gate, tones: { no: 'warn' } }, 'no'), 'warn', 'tones win over halt_on');
assert.deepEqual([formTone(gate, 'yes'), formTone(risk, 'low'), rowTone(risk, 'low'), rowTone(risk, 'high')], ['pass', '', 'pass', 'warn']);
assert.equal(formTone({ name: 'verdict', type: 'choice' }, 'fail'), '', 'a typed field is not a result by its name');
assert.deepEqual([formTone('verdict', 'fail'), rowTone('recommendation', 'proceed'), rowTone('verdict', 'proceed')], ['fail', 'pass', '']);
assert.deepEqual(resultRows({ form: { fields: [risk, gate], values: { risk: 'low', gate: 'yes' } } }).map((r) => r.f.name), ['gate', 'risk']);
assert.ok(isBodyField({ name: 'x', type: 'text', display: 'body' }) && !isBodyField({ name: 'findings', type: 'text' }));
assert.ok(isCompactField({ name: 'x', type: 'text', display: 'compact' }) && !isCompactField({ name: 'tests', type: 'text' }));
assert.equal(fieldLabel({ name: 'short', type: 'text', summary_of: 'long' }), 'long');
// The old single schema and the new split wire format agree, including false and zero.
const { itemIO } = await import(process.env.STATIC + '/app/lib/item-io.js');
const { cardModel, submitBody } = await import(process.env.STATIC + '/app/lib/cards.js');
const context = { name: 'goal', type: 'text', fill: 'input', locked: true };
const answer = { name: 'count', type: 'number', fill: 'output', required: true };
const person = { role: 'human', key: 'q', state: 'waiting' };
const legacy = { ...person, title: 'Count', goal: 'How many?', constraints: ['Use digits'], form: {
  fields: [{ ...context, value: 'Count records' }, { ...answer, fill: 'input', locked: false }], values: { count: 0 } } };
const split = { ...person, headline: 'Count', input_prompt: 'Count\n\nHow many?\n\n- Use digits',
  input_form: { fields: [context], values: { goal: 'Count records' } },
  output_form: { fields: [answer], values: { count: 0 } } };
for (const it of [legacy, split]) {
  const io = itemIO(it);
  assert.equal(io.inputPrompt, split.input_prompt);
  assert.deepEqual(io.inputForm.values, split.input_form.values);
  assert.deepEqual(io.outputForm.values, split.output_form.values);
  assert.ok(io.editable);
  assert.deepEqual(submitBody(cardModel(it)).form, { count: 0 });
  assert.deepEqual(itemIO(it, { form: { count: 2, goal: 'old echoed input' } }).outputForm.values, { count: 2 });
  assert.deepEqual(itemIO(it, {}).outputForm.values, {}, 'an empty historical report never inherits the current form');
  assert.equal(itemIO({ ...it, state: 'done' }).editable, false);
}
console.log('FIELDS OK');
