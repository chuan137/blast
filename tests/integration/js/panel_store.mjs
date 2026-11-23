// The folds (store.expand) survive a reload through localStorage 'blast-panels'; a missing, throwing or
// corrupt store gives today's defaults without errors. No DOM: a stub storage stands in for the browser's.
import assert from 'node:assert/strict';
const S = process.env.STATIC;
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
function stub(init = {}) {
  const data = { ...init };
  return { data, getItem: (k) => (k in data ? data[k] : null), setItem: (k, v) => { data[k] = String(v); }, removeItem: (k) => { delete data[k]; } };
}
const errors = [];
console.error = (...a) => errors.push(a.join(' '));

// Hydrate at module init: what the last visit saved is open again; an untouched key keeps its code default
const ls = stub({ 'blast-panels': JSON.stringify({ v: 1, open: { e1: true, 'diff-wrap': false, 'layout:sidebar': false, bad: 'yes' } }) });
Object.defineProperty(globalThis, 'localStorage', { configurable: true, get: () => ls });
globalThis.window = {};
const store = await import(S + '/app/store.js');
const { expand, persisted, readPanels, writePanels, capPanels, PANELS_KEY, PANELS_CAP } = store;
assert.equal(expand.peek('e1'), true);
assert.equal(expand.get('diff-wrap'), false);
assert.equal(expand.peek('layout:sidebar'), false);
assert.equal(expand.peek('bad'), undefined, 'a non-boolean value is dropped');
assert.equal(expand.peek('never'), undefined, 'an untouched key keeps the code default');

// Set saves (debounced), with the newest set last; delete and undefined forget the key
expand.set('turn:t1:2', true);
expand.set('e1', false);
assert.equal(JSON.parse(ls.data[PANELS_KEY]).open.e1, true, 'not written before the debounce');
await wait(260);
let saved = JSON.parse(ls.data[PANELS_KEY]);
assert.equal(saved.v, 1);
assert.deepEqual(Object.keys(saved.open), ['diff-wrap', 'layout:sidebar', 'turn:t1:2', 'e1']);
assert.equal(saved.open.e1, false);
expand.delete('turn:t1:2');
expand.set('diff-wrap', undefined);
expand.flush();
saved = JSON.parse(ls.data[PANELS_KEY]);
assert.deepEqual(saved.open, { 'layout:sidebar': false, e1: false });
assert.equal(expand.peek('turn:t1:2'), undefined);
// a set that changes nothing does not write
ls.data[PANELS_KEY] = 'sentinel';
expand.set('e1', false); expand.flush();
assert.equal(ls.data[PANELS_KEY], 'sentinel');

// Corrupt JSON, a wrong version or a wrong shape read as nothing saved
for (const raw of ['{not json', JSON.stringify({ v: 2, open: { a: true } }), JSON.stringify({ v: 1, open: [true] }), 'null', '42', JSON.stringify({ v: 1 })])
  assert.deepEqual(readPanels(stub({ [PANELS_KEY]: raw })), [], raw);
assert.deepEqual(readPanels(null), []);
assert.deepEqual(readPanels(stub()), []);

// Throwing storage: reads give defaults, writes are ignored, the store still works in memory
const thrower = { getItem() { throw new Error('denied'); }, setItem() { throw new Error('quota'); } };
assert.deepEqual(readPanels(thrower), []);
writePanels([['a', true]], thrower);
const mem = persisted(undefined, { read: () => readPanels(thrower), write: (e) => writePanels(e, thrower), delay: 0 });
mem.set('a', true); mem.flush();
assert.equal(mem.peek('a'), true);

// The cap: the oldest set go first; layout:* choices are never pruned
const many = [['layout:panel', false]];
for (let i = 0; i < PANELS_CAP + 20; i++) many.push(['k' + i, true]);
const kept = capPanels(many);
assert.equal(kept.length, PANELS_CAP + 1);
assert.equal(kept[0][0], 'layout:panel');
assert.equal(kept[1][0], 'k20');
const capped = stub();
writePanels(many, capped);
const back = Object.keys(JSON.parse(capped.data[PANELS_KEY]).open);
assert.equal(back.length, PANELS_CAP + 1);
assert.ok(!back.includes('k0') && back.includes('k' + (PANELS_CAP + 19)));

// A storage that throws on access (privacy mode) and none at all: module init gives defaults
for (const getter of [() => { throw new Error('SecurityError'); }, () => undefined]) {
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, get: getter });
  const fresh = await import(S + '/app/store.js?' + Math.random());
  assert.equal(fresh.expand.peek('e1'), undefined);
  fresh.expand.set('e1', true); fresh.expand.flush();
  assert.equal(fresh.expand.peek('e1'), true);
}
assert.deepEqual(errors, [], 'no console errors');
console.log('PANELS OK');
