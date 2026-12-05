import assert from 'node:assert/strict';
const { rowTone, resultRows, fieldLabel, isBodyField, isOutputField, showVal, isEmpty, isLocked, isShort, fieldKind, tone, formTone, fieldRows, isCompactField } = await import(process.env.STATIC + '/app/lib/fields.js');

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
assert.ok(!isOutputField({ name: 'x', type: 'text', display: 'chip' }) && isOutputField({ name: 'scope', type: 'text' }));
assert.equal(fieldLabel({ name: 'short', type: 'text', summary_of: 'long' }), 'long');
console.log('FIELDS OK');
