// The file panel with attachments (dashboard.html displayFileContent): images draw as <img>, binaries as a download
// link, neither is read as JSON; and the page's uploadRef posts the file the card picked.
import fs from 'node:fs';
import assert from 'node:assert/strict';
import { openPage } from './page_host.mjs';

const state = JSON.parse(fs.readFileSync(process.env.STATE, 'utf8'));
const att = (name, over) => ({ path: 'refs/t1/' + name, filename: name, lang: 'plaintext', lazy: true, size: 2048,
  description: '', original_name: name, ...over });
state.files = {
  'refs/t1/shot.png': att('shot.png', { kind: 'image', mime_type: 'image/png', description: 'a "quoted" <shot>' }),
  'refs/t1/draw.svg': att('draw.svg', { kind: 'image', mime_type: 'image/svg+xml' }),
  'refs/t1/data.bin': att('data.bin', { kind: 'binary', mime_type: 'application/octet-stream', original_name: '<数据>.bin' }),
  'refs/t1/run.log': att('run.log', { kind: 'text', mime_type: 'text/plain' }),
};
const { w, $, settle } = await openPage(state);
const asked = [], base = w.fetch;
let upload = { ok: true, status: 200, body: { path: 'refs/t1/new.png' } };
w.fetch = globalThis.fetch = (url, opts) => {
  asked.push([url, opts]);
  const reply = (ok, status, body) => Promise.resolve({ ok, status, json: () => Promise.resolve(body) });
  if (/upload/.test(url)) return reply(upload.ok, upload.status, upload.body);
  if (/api\/ref\?/.test(url)) return reply(true, 200, { ...state.files['refs/t1/run.log'], content: 'log line', lines: 1 });
  return base(url, opts);
};
const open = async (key) => { w.openWorkspaceFile(key); await settle(); };
const viewer = () => $('#inspector-file-content');
const fileCalls = () => asked.filter(([u]) => /api\/(file|ref)\?/.test(u));

await open('refs/t1/shot.png');
let img = viewer().querySelector('img');
assert.equal(img.getAttribute('src'), '/api/file?project=demo&path=refs%2Ft1%2Fshot.png');
assert.equal(img.getAttribute('alt'), 'a "quoted" <shot>');
w.displayFileContent('refs/t1/shot.png'); await settle();   // a live refresh
assert.equal(viewer().querySelector('img'), img, 'the image is not redrawn');
assert.deepEqual(fileCalls(), [], 'no text is fetched for an image');

await open('refs/t1/draw.svg');
assert.ok(viewer().querySelector('img[alt="draw.svg"]'));
assert.equal(viewer().querySelector('svg'), null, 'SVG is never inlined');

await open('refs/t1/data.bin');
const link = viewer().querySelector('a[download]');
assert.equal(link.getAttribute('href'), '/api/file?project=demo&path=refs%2Ft1%2Fdata.bin');
assert.equal(link.getAttribute('download'), '<数据>.bin');
assert.match(viewer().textContent, /<数据>\.bin/);
assert.match(viewer().textContent, /2\.0 KB/);
assert.deepEqual(fileCalls(), []);

// a workspace image is not listed: its suffix says what it is, and a failed load says so
await open('docs/pic.JPG');
img = viewer().querySelector('img');
assert.equal(img.getAttribute('src'), '/api/file?project=demo&path=docs%2Fpic.JPG');
assert.deepEqual(fileCalls(), []);
img.dispatchEvent(new w.Event('error')); await settle();
assert.equal(viewer().querySelector('img'), null);
assert.match(viewer().textContent, /图片加载失败/);
w.displayFileContent('docs/pic.JPG'); await settle();
assert.match(viewer().textContent, /图片加载失败/, 'a refresh keeps the message');
await open('docs/pic.JPG');
assert.ok(viewer().querySelector('img'), 'reopening tries again');

// a text ref still reads its content
await open('refs/t1/run.log');
assert.match(viewer().textContent, /log line/);

// the page's upload
const file = new w.File(['x'], 'new.png', { type: 'image/png' });
assert.equal((await w.uploadRef('t1', file)).path, 'refs/t1/new.png');
const [url, opts] = asked.filter(([u]) => /upload/.test(u)).pop();
assert.equal(url, '/api/refs/t1/upload?project=demo');
assert.equal(opts.method, 'POST');
assert.equal(opts.body.get('file').name, 'new.png');
upload = { ok: false, status: 413, body: { error: 'too big' } };
assert.equal((await w.uploadRef('t1', file)).error, 'too big');
assert.equal(w.STREAM_CTX.uploadRef, w.uploadRef);
assert.equal(w.ITEM_CTX.uploadRef, w.uploadRef);

console.log('ATTACHMENT PANEL OK');
process.exit(0);
