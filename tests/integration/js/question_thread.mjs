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
const ctx = { openFile() {}, fileModel: f => f, copyText() {}, retryComment: k => calls.push('retry:' + k), focusComposer: () => calls.push('focus') };
const draw = async () => {
  const it = L.itemByKey(task, 'q'), thread = L.itemThread(task, 'q');
  ui.renderItemView(c, { task, item: it, thread, ctx });
  await tick();
};

await draw();
const ok = c.querySelector('.msg.is-comment');
assert.ok(ok, 'the agent comment is drawn as a comment');
assert.ok(!ok.classList.contains('is-running'), 'a completed comment has no running halo');
assert.ok(ok.querySelector('.msg-gutter .msg-avatar'), 'it has the agent avatar');
assert.ok(!ok.classList.contains('is-person'), 'an agent, not a person');
assert.match(ok.textContent, /Because 80 needs root\./);
assert.ok(!/<resolution>/.test(ok.textContent), 'the tag is not shown');
assert.match(ok.querySelector('.msg-quote').textContent, /Proposed conclusion\s*Use 8080\./);
assert.equal(c.querySelectorAll('.msg.is-reply.is-person').length, 3, 'the person');
assert.equal(c.querySelectorAll('.msg[data-turn]').length, 0, 'no run chrome for a comment turn');
const fails = c.querySelectorAll('.msg-sys.is-fail');
assert.equal(fails.length, 2);
assert.match(fails[0].textContent, /agent failed/);
assert.equal(fails[0].querySelector('button'), null, 'only the latest failure offers an action');
assert.match(fails[1].textContent, /agent session lost/);
fails[1].querySelector('[data-act="fresh"]').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(calls, ['focus']);

// a plain failure of the latest turn offers Retry
task.events = task.events.slice(0, 4);
await draw();
const retry = c.querySelector('.msg-sys [data-act="retry_comment"]');
assert.ok(retry && retry.textContent === 'Retry');
retry.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(calls, ['focus', 'retry:q']);

// on the root's page a step's cards retry, reply to and discuss that step
{
  const nested = JSON.parse(JSON.stringify(task));
  delete nested._threadCounts;
  nested.items.find(i => i.key === 'q').parent = 'root';
  nested.items.push({ key: 'root', title: 'Root', role: 'implementer', state: 'waiting', stored: 'open', after: [], parent: null });
  const to = [];
  const rc = document.createElement('div'); document.body.appendChild(rc);
  ui.renderItemView(rc, { task: nested, item: L.itemByKey(nested, 'root'), thread: L.itemThread(nested, 'root'), ctx: { ...ctx, replyTo: k => to.push(k) } });
  await tick();
  const press = el => el.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
  calls.length = 0;
  press(rc.querySelector('[data-act="retry_comment"]'));
  assert.deepEqual(calls, ['retry:q']);
  press(rc.querySelector('[data-child="q"] [data-act="reply-to"]'));
  assert.deepEqual(to, ['q']);
  ui.clear(rc); rc.remove();
  calls.length = 0; calls.push('focus', 'retry:q');
}

// a turn in flight: one quiet line with a counter, no typing animation
const s = task.events[2], f = task.events[3];
task.events = [{ ...s, id: 't1#50', seq: 50, timestamp: Date.now() / 1000 - 75 }];
await draw();
assert.ok(c.querySelector('.msg.is-root.st-you:not(.is-running)'), 'the opening question stays static during a comment');
const wait = c.querySelector('.msg.is-comment-run');
assert.ok(wait.classList.contains('is-running'), 'the active comment shows the running halo');
assert.match(wait.textContent, /working… 1m 1\ds/);
assert.match(wait.textContent, /taking long/);
assert.equal(wait.querySelector('.dots'), null);
console.log('QUESTION OK');
process.exit(0);   // the working line's timer keeps the process alive
