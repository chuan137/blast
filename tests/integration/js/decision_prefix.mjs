// Turns recorded before the decision flag existed still draw as decisions when their first line starts with a
// decision prefix. A first line that only mentions a decision is a plain turn.
import fs from 'node:fs';
import assert from 'node:assert/strict';
import { openPage } from './page_host.mjs';

const state = JSON.parse(fs.readFileSync(process.env.STATE, 'utf8'));
const { $$ } = await openPage(state);

const card = (s) => $$('#view-thread [data-topic]').find((el) => el.textContent.includes(s));
const isDecision = (el) => !!el && (el.matches('[data-decision="1"]') || !!el.querySelector('[data-decision="1"]'));

for (const s of ['先用 LRU', '选 ARC 作为缓存', '上线前先压测']) {
  const el = card(s);
  assert.ok(el, `the turn "${s}" draws`);
  assert.ok(isDecision(el), `"${s}" draws as a decision (its first line starts with a decision prefix)`);
  assert.match(el.querySelector('.msg-badge.is-decision')?.textContent, /决策/, `"${s}" carries the 决策 badge`);
}

const plain = card('是否上 ARC');
assert.ok(plain, 'the plain turn draws');
assert.equal(isDecision(plain), false, 'a first line that only mentions a decision is not highlighted');
assert.equal(plain.querySelector('.msg-badge.is-decision'), null);
console.log('PREFIX OK');
process.exit(0);
