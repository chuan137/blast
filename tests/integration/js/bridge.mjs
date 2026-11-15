import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node','Element','HTMLElement','Text','MouseEvent','Event']) globalThis[k] = dom.window[k];
const S = process.env.STATIC;
await import(S + '/app/index.js');
const ui = dom.window.blastUI;
const tick = () => new Promise(r => setTimeout(r, 0));

// canonical form of a DOM subtree: what innerHTML would have produced, minus inline handlers
function canon(node) {
  if (node.nodeType === 3) return JSON.stringify(node.data);
  if (node.nodeType !== 1) return '';
  const attrs = [...node.attributes].filter(a => !a.name.startsWith('on') &&
      !(['input','textarea'].includes(node.localName) && a.name === 'value'))
    .map(a => `${a.name}=${JSON.stringify(a.name === 'style' ? a.value.replace(/;\s*$/, '') : a.value)}`).sort().join(' ');
  const extra = ['input','textarea'].includes(node.localName) ? ` .value=${JSON.stringify(node.value)}` : '';
  return `<${node.namespaceURI === 'http://www.w3.org/2000/svg' ? 'svg:' : ''}${node.localName} ${attrs}${extra}>` +
    [...node.childNodes].map(canon).join('') + `</${node.localName}>`;
}
const reference = html => { const d = document.createElement('div'); d.innerHTML = html; return [...d.childNodes].map(canon).join(''); };
const draw = async (html) => { const c = document.createElement('div'); ui.renderHtml(c, html); await tick(); return c; };
const same = async (name, html) => { const c = await draw(html); assert.equal([...c.childNodes].map(canon).join(''), reference(html), name); return c; };

await same('plain', '<div class="a" title="x &amp; y"><span class="b">t &amp; &lt;i&gt; é</span></div>');
await same('attrs', '<div tabindex="0" role="button" aria-expanded="false" aria-hidden="true" style="color: red" data-eid="t1#2" id="entry-x" class="a"></div>');
await same('links', '<a href="refs/a.md" target="_blank" rel="noopener" class="f">a</a>');
await same('table', '<table><tr><td>x</td><td>y</td></tr></table>');
await same('inline', '<p>a <b>b</b> <code>c</code> <em>d</em> <strong>e</strong></p><pre>l1\nl2</pre><blockquote>q</blockquote><ul><li>i</li></ul>');
await same('comment', '<div>a<!-- gone -->b</div>');
const svg = await same('svg', '<span class="i"><svg viewBox="0 0 24 24" class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M13.5 3.5H7" stroke-linejoin="round"/></svg></span>');
assert.equal(svg.querySelector('path').namespaceURI, 'http://www.w3.org/2000/svg');
assert.equal(svg.querySelector('svg').getAttribute('viewBox'), '0 0 24 24');

// details: open state follows the markup, both ways
const d1 = await same('details open', '<details class="x" open><summary>s</summary><div>b</div></details>');
assert.equal(d1.querySelector('details').open, true);
const c2 = document.createElement('div');
ui.renderHtml(c2, '<details class="x"><summary>s</summary></details>'); await tick();
const det = c2.querySelector('details'); assert.equal(det.open, false);
ui.renderHtml(c2, '<details class="x" open><summary>s</summary></details>'); await tick();
assert.equal(c2.querySelector('details'), det); assert.equal(det.open, true);
ui.renderHtml(c2, '<details class="x"><summary>s</summary></details>'); await tick();
assert.equal(det.open, false, 'closing follows the markup');

// inline handlers run with this = element and event, and see page globals
globalThis.log = [];
globalThis.pageFn = function (el, e) { globalThis.log.push([el.dataset.p, e.type]); }; globalThis.pageVar = 5;
const hc = await draw('<div><button type="button" data-p="z" onclick="pageFn(this, event); log.push(pageVar)">go</button></div>');
hc.querySelector('button').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(globalThis.log, [['z', 'click'], 5]);
assert.equal(hc.querySelector('button').getAttribute('onclick'), null, 'no inline attribute is left behind');

// a draft the person typed survives a render that carries it, and a render that clears it clears the field
const tc = document.createElement('div');
const form = d => `<div class="a"><textarea class="t" rows="2" placeholder="p">${d}</textarea><input class="i" type="text" value="${d}"></div>`;
ui.renderHtml(tc, form('')); await tick();
const ta = tc.querySelector('textarea'), inp = tc.querySelector('input');
ta.value = 'typed'; inp.value = 'typed';
ui.renderHtml(tc, form('typed')); await tick();
assert.equal(tc.querySelector('textarea'), ta); assert.equal(ta.value, 'typed'); assert.equal(inp.value, 'typed');
ui.renderHtml(tc, form('')); await tick();
assert.equal(ta.value, '', 'sent: textarea cleared'); assert.equal(inp.value, '', 'sent: input cleared');
assert.equal(ta.getAttribute('rows'), '2'); assert.equal(ta.getAttribute('placeholder'), 'p');

// times that other code rewrites in place are replaced by the next render
const sc = document.createElement('div');
const since = t => `<div><span data-since="1" data-prefix="started ">${t}</span></div>`;
ui.renderHtml(sc, since('started 1m')); await tick();
sc.querySelector('span').textContent = 'started 2m';   // what refreshRelativeTimes does
ui.renderHtml(sc, since('started 3m')); await tick();
assert.equal(sc.querySelector('span').textContent, 'started 3m');
assert.equal(sc.querySelector('span').dataset.since, '1');

// stream: blocks keep their nodes when unchanged, siblings stay siblings, a new task is a new stream
const st = document.createElement('div');
const blk = (k, h) => ({ key: k, html: h });
const A = '<div class="day-sep">Mon</div>', M1 = '<div class="msg" data-eid="e1"><span class="msg-text">one</span></div>', M2 = '<div class="msg" data-eid="e2">two</div>';
ui.renderStream(st, { blocks: [blk('d', A), blk('e1', M1), blk('e2', M2)], taskId: 't1', emptyHtml: '<div class="py-8">none</div>' }); await tick();
const stream = st.querySelector('.stream');
assert.deepEqual([...stream.children].map(e => e.className), ['day-sep', 'msg', 'msg'], 'blocks are direct children of .stream');
const [n0, n1, n2] = stream.children;
n1.classList.add('is-open');                                     // what toggleMsg does
ui.renderStream(st, { blocks: [blk('d', A), blk('e1', M1), blk('e2', M2), blk('e3', '<div class="msg" data-eid="e3">3</div>')], taskId: 't1', emptyHtml: '' }); await tick();
assert.equal(st.querySelector('.stream'), stream);
assert.deepEqual([...stream.children].slice(0, 3), [n0, n1, n2], 'unchanged blocks keep their nodes');
assert.ok(n1.classList.contains('is-open'), 'an unchanged block keeps what was toggled in it');
assert.equal(stream.children.length, 4);
ui.renderStream(st, { blocks: [blk('d', A), blk('e1', M1.replace('one', 'ONE')), blk('e2', M2)], taskId: 't1', emptyHtml: '' }); await tick();
assert.equal(stream.children.length, 3);
assert.equal(stream.children[1].querySelector('.msg-text').textContent, 'ONE');
ui.renderStream(st, { blocks: [blk('d', A), blk('e1', M1)], taskId: 't2', emptyHtml: '' }); await tick();
assert.notEqual(st.querySelector('.stream'), stream, 'another task: a new stream');
ui.renderStream(st, { blocks: [], taskId: 't2', emptyHtml: '<div class="py-8">No entries yet.</div>' }); await tick();
assert.equal(st.textContent, 'No entries yet.'); assert.equal(st.querySelector('.stream'), null);
ui.clear(st); assert.equal(st.innerHTML, '');
console.log('BRIDGE OK'); process.exit(0);
