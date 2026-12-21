// Opens the whole dashboard (dashboard.html, its script included) in jsdom on one board, as the page
// loads it from /api/state. Each POST the page makes is recorded in `posts` as [url, body].
import { JSDOM } from 'jsdom';
import fs from 'node:fs';

export async function openPage(state, posts = []) {
  const S = process.env.STATIC;
  const htmlText = fs.readFileSync(S + '/dashboard.html', 'utf8');
  globalThis.window = {};
  await import(S + '/app/index.js');
  const blastUI = globalThis.window.blastUI;
  const appScript = [...htmlText.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]).pop();
  const body = htmlText.replace(/<script[\s\S]*?<\/script>/g, '').replace('</body>', () => '<script>' + appScript.replace(/<\/script>/g, '<\\/script>') + '</script></body>');
  const json = (b) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(JSON.stringify(b))) });
  const dom = new JSDOM(body, { url: 'http://localhost/?project=demo#t1', runScripts: 'dangerously', pretendToBeVisual: true,
    beforeParse(w) {
      globalThis.window = w; globalThis.document = w.document;
      for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = w[k];
      w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
      w.Element.prototype.scrollTo = function () {}; w.Element.prototype.scrollIntoView = function () {};
      w.ResizeObserver = class { observe() {} disconnect() {} }; w.IntersectionObserver = class { observe() {} disconnect() {} };
      w.EventSource = class { constructor() {} close() {} };
      w.fetch = (url, opts) => {
        if (opts && opts.method === 'POST') { posts.push([url, JSON.parse(opts.body)]); return json({ status: 'ok', id: 't1.99' }); }
        if (/api\/tasks\/buddy/.test(url)) return json({ turns: [], running: null });
        if (/api\/projects/.test(url)) return json({ projects: [{ id: 'demo', name: 'demo' }] });
        if (/api\/state/.test(url)) return json(state);
        return Promise.reject(new Error('unexpected fetch ' + url));
      };
    } });
  const w = dom.window;
  w.blastUI = blastUI; Object.assign(w, blastUI.lib);
  globalThis.fetch = w.fetch;   // the modules run in this realm; in a browser it is the page's fetch
  const settle = async () => { for (let i = 0; i < 10; i++) await new Promise((r) => setTimeout(r, 2)); };
  await settle(); await settle();
  for (const k of Object.getOwnPropertyNames(w)) if (!(k in globalThis) && ['function', 'object'].includes(typeof w[k])) globalThis[k] = w[k];
  const $ = (s) => w.document.querySelector(s), $$ = (s) => [...w.document.querySelectorAll(s)];
  const click = async (el) => { el.click(); await settle(); };
  const type = async (el, v) => { el.value = v; el.dispatchEvent(new w.Event('input', { bubbles: true })); await settle(); };
  return { w, $, $$, click, type, settle };
}
