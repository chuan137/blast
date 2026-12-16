import assert from 'node:assert/strict';
import fs from 'node:fs';
import { JSDOM } from 'jsdom';
import { branchThread, compactTimeline, itemThread } from '../../../blast/static/app/lib/thread.js';

const task = JSON.parse(fs.readFileSync(0, 'utf8'));
const expected = ['red', 'core', 'wire', 'verify', 'g/review'];
const branch = branchThread(task, 'g');
assert.deepEqual(branch.steps.map(step => step.key), expected);
assert.deepEqual(branch.cards.map(card => card.itemKey), expected);
assert.deepEqual(compactTimeline(task, 'g').filter(row => row.parent === 'g').map(row => row.key), expected);

const dom = new JSDOM('<div id="detail"></div>', { url: 'http://localhost' });
globalThis.window = dom.window;
globalThis.document = window.document;
await import('../../../blast/static/app/index.js');
const detail = document.querySelector('#detail');
window.blastUI.renderItemView(detail, {task, item: task.items.find(it => it.key === 'g'),
  thread: itemThread(task, 'g'), ctx: {}});
assert.match(detail.querySelector('.is-root').textContent, /0\/5 done/);
assert.deepEqual([...detail.querySelectorAll('[data-child]')].map(el => el.dataset.child), expected);
const {render} = await import('preact');
render(null, detail);
dom.window.close();
