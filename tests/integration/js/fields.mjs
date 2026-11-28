import assert from 'node:assert/strict';
const { showVal, isEmpty, isLocked, isShort, fieldKind, tone, formTone, fieldRows, isCompactField } = await import(process.env.STATIC + '/app/lib/fields.js');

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
console.log('FIELDS OK');
