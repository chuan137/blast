// A question's thread in a real DOM: comments (author, time, dot), the resolution under the comment, the
// working line, a failed turn's "agent failed · Retry" line and what it calls.
import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = dom.window[k];
const S = process.env.STATIC;
await import(S + '/app/index.js');
const ui = globalThis.window.blastUI;
const L = await import(S + '/app/lib/index.js');
const task = JSON.parse(process.env.TASK);
const tick = () => new Promise(r => setTimeout(r, 0));
const c = document.getElementById('c');
const calls = [];
const ctx = { openFile() {}, fileModel: f => f, copyText() {}, retryComment: () => calls.push('retry'), focusComposer: () => calls.push('focus') };
const draw = async () => {
  const it = L.itemByKey(task, 'q'), thread = L.itemThread(task, 'q');
  ui.renderItemView(c, { task, item: it, thread, header: L.itemHeader(task, it, thread), composerReason: '', dockStatus: true, ctx });
  await tick();
};

await draw();
const ok = c.querySelector('.th-msg.is-comment');
assert.ok(ok, 'the agent comment is drawn as a comment');
assert.ok(ok.querySelector('.th-gutter .sb-mark, .th-gutter .msg-who, .th-gutter i, .th-gutter span'), 'it has the agent mark');
assert.ok(!ok.querySelector('.msg-ring'), 'a filled dot, not the person ring');
assert.match(ok.textContent, /Because 80 needs root\./);
assert.ok(!/<resolution>/.test(ok.textContent), 'the tag is not shown');
assert.match(ok.querySelector('.th-concl').textContent, /Proposed conclusion\s*Use 8080\./);
assert.equal(c.querySelectorAll('.th-msg.is-reply .msg-ring').length, 3, 'the person: a hollow ring');
assert.equal(c.querySelectorAll('.th-msg[data-turn]').length, 0, 'no run chrome for a comment turn');
const fails = c.querySelectorAll('.th-cfail');
assert.equal(fails.length, 2);
assert.match(fails[0].textContent, /agent failed/);
assert.equal(fails[0].querySelector('button'), null, 'only the latest failure offers an action');
assert.match(fails[1].textContent, /agent session lost/);
fails[1].querySelector('[data-act="fresh"]').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(calls, ['focus']);

// a plain failure of the latest turn offers Retry
task.events = task.events.slice(0, 4);
await draw();
const retry = c.querySelector('.th-cfail [data-act="retry_comment"]');
assert.ok(retry && retry.textContent === 'Retry');
retry.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(calls, ['focus', 'retry']);

// a turn in flight: one quiet line with a counter, no typing animation
const s = task.events[2], f = task.events[3];
task.events = [{ ...s, id: 't1#50', seq: 50, timestamp: Date.now() / 1000 - 75 }];
await draw();
const wait = c.querySelector('.th-wait');
assert.match(wait.textContent, /working… 1m 1\ds/);
assert.match(wait.textContent, /taking long/);
assert.equal(wait.querySelector('.dots'), null);
console.log('QUESTION OK');
process.exit(0);   // the working line's timer keeps the process alive
