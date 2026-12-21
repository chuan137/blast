// The main thread (dashboard.html) around an explicit decision: the decision stays in place (no fold, badge, points
// open), the turns before and after it fold on either side, and the order of the cards is the order of the board.
// The plain request check runs first: a plain request keeps its 64-character preview.
import fs from 'node:fs';
import assert from 'node:assert/strict';
import { openPage } from './page_host.mjs';

// Also written in test_dashboard_decision_dom.py.
const LONG = 'Long plain request about the cache rollout, with every detail the planner needs to decide it. TAILMARK';
const state = JSON.parse(fs.readFileSync(process.env.STATE, 'utf8'));
const { $, $$ } = await openPage(state);

const thread = () => $('#view-thread');
const byText = (s) => $$('#view-thread [data-topic]').find((el) => el.textContent.includes(s));
const isDecision = (el) => !!el && (el.matches('[data-decision="1"]') || !!el.querySelector('[data-decision="1"]'));

// 3. a plain request keeps its 64-character preview and its full text behind 查看原文
const L = byText('Long plain request');
assert.ok(L, 'the long request draws in the thread');
assert.ok(L.textContent.includes(LONG.slice(0, 63) + '…'), 'a plain request previews 63 characters and an ellipsis');
assert.ok(!L.textContent.includes('TAILMARK'), 'the rest of a plain request stays behind 查看原文');
assert.equal(L.querySelector('[data-act="request-text"]')?.getAttribute('aria-expanded'), 'false');
assert.equal(isDecision(L), false, 'a plain request is no decision');

// 1. the decision (D) sits between two folded turns (A, B) and before the work cards (W, W2), in board order
const A = byText('Plan the cache rollout.');
const B = byText('Also cap the size at 1000.');
const D = $('#view-thread [data-decision="1"]');
const W = $('#view-thread [data-eid="item:impl"]');
const W2 = $('#view-thread [data-eid="item:review"]');
assert.ok(thread(), 'the thread draws');
for (const [name, el] of Object.entries({ A, B, D, W, W2 })) assert.ok(el, `${name} draws in the thread`);

const fold = (el) => el.closest('.topic-history');
assert.ok(fold(A), 'the turn before the decision folds into a history');
assert.ok(fold(B), 'the turn after the decision folds into a history');
assert.notEqual(fold(A), fold(B), 'the two turns fold into different histories');
assert.equal(fold(D), null, 'the decision is in no history');
assert.equal($$('#view-thread [data-decision="1"]').length, 1, 'one decision on the board draws one card');
assert.match(D.textContent, /\[决策\]/, 'the decision card carries the [决策] badge');
for (const point of ['LRU: simple, ignores cost', 'ARC: 91% hit rate on the trace', 'Reply A or B.']) {
  assert.ok(D.textContent.includes(point), `the decision shows its point: ${point}`);
}
assert.equal(D.querySelector('details:not([open])'), null, 'the decision points are open by default');
const toggle = D.querySelector('[data-act="request-text"]');
assert.ok(!toggle || toggle.getAttribute('aria-expanded') === 'true', 'no collapsed preview hides the decision');

const order = [A, D, B, W, W2];
for (let i = 1; i < order.length; i++) {
  assert.ok(order[i - 1].compareDocumentPosition(order[i]) & 4, `card ${i + 1} follows card ${i} as the board has it`);
}
console.log('DECISION OK');
process.exit(0);
