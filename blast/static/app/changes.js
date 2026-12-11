// The right panel's Changes tab: ONE diff view (docs/design/step-outputs-and-diff.md) and its Tier 2 nav row
// (docs/design/inspector-toolbar.md). The row (DvSub, drawn into #inspector-sub under the tab bar): the source
// picker (the task total or one step's run), ‹ › through the sources, "All changes" back to the total, ↑ n / N ↓
// through the files (n / N opens the file-jump popover), the stat at wide widths and ⋯ (Wrap, on by default: no
// horizontal scroll; Collapse/Expand all; where the diff was read; the shared-worktree warning). Below it every
// file's hunks in one continuous scroll — no per-file click. Keys (changesKey): j k files, , . steps, Esc.
// Each file has a sticky header (muted dir/ + bold name, status badge, +A −D, chevron) and rows with two
// line-number gutters (old | new), a sign column and the code, highlighted per line with window.hljs when the
// file is expanded. Large (> LARGE lines) and binary files start collapsed.
//
// Diff props: { data ({loading}|{error}|/api/diff payload), items ([{item, title, files, added, deleted}]),
//   source ('' = task total, else an item key), focus ({ path, seq }: scroll to and expand that file once per seq),
//   taskId, sub (the Tier 2 host; without one the row leads the view), onPick(source), onFocus(path) }
import { render } from 'preact';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'preact/hooks';
import { Icon } from './icons.js';
import { html } from './html.js';
import { expand } from './store.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');
const nextFrame = (f) => (typeof requestAnimationFrame === 'function' ? requestAnimationFrame(f) : setTimeout(f, 0));
const plural = (n, w) => n + ' ' + w + (n === 1 ? '' : 's');
const WHERE = { worktree: 'live worktree', commit: 'merged', branch: 'branch', run: 'step run' };
const BADGE = { added: 'A', deleted: 'D', renamed: 'R', modified: 'M' };
export const LARGE = 300;   // diff lines above which a file starts collapsed

// File extension -> highlight.js language (only ones its common bundle knows; others stay plain)
const LANG = {
  py: 'python', js: 'javascript', mjs: 'javascript', cjs: 'javascript', jsx: 'javascript', ts: 'typescript', tsx: 'typescript',
  json: 'json', md: 'markdown', html: 'xml', htm: 'xml', xml: 'xml', svg: 'xml', css: 'css', scss: 'scss', less: 'less',
  sh: 'bash', bash: 'bash', zsh: 'bash', yml: 'yaml', yaml: 'yaml', toml: 'ini', ini: 'ini', cfg: 'ini', go: 'go', rs: 'rust',
  rb: 'ruby', java: 'java', kt: 'kotlin', swift: 'swift', c: 'c', h: 'c', cc: 'cpp', cpp: 'cpp', hpp: 'cpp', cs: 'csharp',
  php: 'php', sql: 'sql', lua: 'lua', pl: 'perl', r: 'r', diff: 'diff', mk: 'makefile', dockerfile: 'dockerfile',
};

export function langOf(path) {
  const name = String(path || '').split('/').pop().toLowerCase();
  if (name === 'dockerfile') return 'dockerfile';
  if (name === 'makefile') return 'makefile';
  const ext = name.includes('.') ? name.split('.').pop() : '';
  return LANG[ext] || '';
}

// One line as highlighted markup, or null (plain text) when hljs is missing, the language unknown or it throws
function hl(hljs, lang, text) {
  if (!hljs || !lang || !text || text.length > 2000) return null;
  try { return hljs.highlight(text, { language: lang, ignoreIllegals: true }).value; } catch (e) { return null; }
}

// ---- Word-level diff: the changed middle of a del/add line pair --------------------------------------------
const isWord = (c) => /[A-Za-z0-9_$]/.test(c || '');

// The changed span of two lines: { del: [s, e], add: [s, e] } (character offsets), or null when the lines are
// identical or share too little for a highlight to help. The common prefix/suffix snap back to word boundaries,
// so a renamed identifier highlights whole.
export function wordRanges(a, b) {
  a = String(a == null ? '' : a); b = String(b == null ? '' : b);
  if (a === b) return null;
  const max = Math.min(a.length, b.length);
  let p = 0;
  while (p < max && a[p] === b[p]) p++;
  while (p > 0 && isWord(a[p - 1]) && (isWord(a[p]) || isWord(b[p]))) p--;
  let s = 0;
  while (s < max - p && a[a.length - 1 - s] === b[b.length - 1 - s]) s++;
  while (s > 0 && isWord(a[a.length - s]) && (isWord(a[a.length - 1 - s]) || isWord(b[b.length - 1 - s]))) s--;
  const common = p + s;
  if (!common || common < 0.25 * Math.max(a.length, b.length)) return null;   // the whole line changed
  return { del: [p, a.length - s], add: [p, b.length - s] };
}

// Pair each run of N deleted lines with the N added lines right after it (a 1:1 rewrite) and give each line its
// changed span. Returns { lineIndex: [s, e] } for one hunk's lines.
export function pairWords(lines) {
  const out = {};
  for (let i = 0; i < lines.length;) {
    if (lines[i].type !== 'del') { i++; continue; }
    let d = i;
    while (d < lines.length && lines[d].type === 'del') d++;
    let a = d;
    while (a < lines.length && lines[a].type === 'add') a++;
    const n = d - i;
    if (a - d === n) {
      for (let k = 0; k < n; k++) {
        const r = wordRanges(lines[i + k].text, lines[d + k].text);
        if (r) { out[i + k] = r.del; out[d + k] = r.add; }
      }
    }
    i = a > d ? a : d;
  }
  return out;
}

// Wrap the text characters [s, e) of an HTML fragment (highlight.js output: spans and escaped text) in
// <span class="dv-w">, closing and reopening it around tags so the markup stays well nested.
export function markRange(markup, s, e) {
  if (!(e > s)) return markup;
  let out = '', pos = 0, open = false;
  const re = /(<[^>]*>)|(&[#a-zA-Z0-9]+;)|([^<&]+)|(&)/g;
  let m;
  const enter = (on) => { if (on && !open) { out += '<span class="dv-w">'; open = true; } else if (!on && open) { out += '</span>'; open = false; } };
  while ((m = re.exec(markup))) {
    if (m[1]) { if (open) { out += '</span>'; open = false; } out += m[1]; continue; }
    if (m[2] || m[4]) { enter(pos >= s && pos < e); out += m[0]; pos++; continue; }
    const t = m[3];
    for (let i = 0; i < t.length;) {
      const inside = pos >= s && pos < e;
      const stop = inside ? Math.min(t.length, i + (e - pos)) : pos < s ? Math.min(t.length, i + (s - pos)) : t.length;
      enter(inside);
      out += t.slice(i, stop);
      pos += stop - i; i = stop;
    }
  }
  enter(false);
  return out;
}

const lineCount = (f) => (f.hunks || []).reduce((n, h) => n + h.lines.length, 0);
const startsCollapsed = (f) => !!f.binary || lineCount(f) > LARGE;
const foldKey = (taskId, source, path) => 'diff:' + (taskId || '') + ':' + (source || '') + ':' + path;
const isOpen = (taskId, source, f) => { const v = expand.get(foldKey(taskId, source, f.path)); return v === undefined ? !startsCollapsed(f) : v; };

function Stat({ a, d }) {
  return html`<span class="dv-stat"><span class="dv-a">+${a || 0}</span> <span class="dv-d">−${d || 0}</span></span>`;
}

function splitPath(p) {
  const i = String(p).lastIndexOf('/');
  return i < 0 ? ['', p] : [p.slice(0, i + 1), p.slice(i + 1)];
}

function PathLabel({ path }) {
  const [dir, name] = splitPath(path);
  return html`<span class="dv-path" title=${path}>${dir ? html`<span class="dv-dir">${dir}</span>` : null}<b>${name}</b></span>`;
}

function Badge({ status }) {
  const s = status || 'modified';
  return html`<span class=${'dv-badge is-' + s} title=${s}>${BADGE[s] || 'M'}</span>`;
}

// The hunk header: the @@ range bold-ish, the function context after it muted
function HunkHead({ header }) {
  const m = /^(@@[^@]*@@)(.*)$/.exec(header || '');
  return html`<div class="dv-hunk" role="separator"><span class="dv-hunk-r">${m ? m[1] : header}</span>${m && m[2].trim() ? html`<span class="dv-hunk-c">${m[2]}</span>` : null}</div>`;
}

// span: the changed [s, e) of a paired line (word diff), highlighted inside the syntax colours
function Code({ line, lang, span }) {
  const markup = hl(typeof window !== 'undefined' ? window.hljs : null, lang, line.text);
  if (markup != null) {
    return html`<code class="dv-code" dangerouslySetInnerHTML=${{ __html: span ? markRange(markup, span[0], span[1]) : markup }}></code>`;
  }
  const t = line.text || '';
  if (span && span[1] > span[0]) {
    return html`<code class="dv-code">${t.slice(0, span[0])}<span class="dv-w">${t.slice(span[0], span[1])}</span>${t.slice(span[1])}</code>`;
  }
  return html`<code class="dv-code">${t || ' '}</code>`;
}

function FileBody({ f }) {
  const lang = langOf(f.path);
  // widest line number decides the gutter width, so both gutters line up across hunks
  const max = useMemo(() => (f.hunks || []).reduce((m, h) => h.lines.reduce((n, l) => Math.max(n, l.old || 0, l.new || 0), m), 0), [f]);
  const digits = Math.max(2, String(max).length);
  const words = useMemo(() => (f.hunks || []).map((h) => pairWords(h.lines)), [f]);
  if (f.binary) return html`<div class="dv-note">Binary file — no text diff</div>`;
  if (!(f.hunks || []).length) return html`<div class="dv-note">${f.status === 'renamed' ? 'Renamed without changes' : 'No text changes'}</div>`;
  return html`<div class="dv-scroll"><div class="dv-lines" style=${'--dv-ln: ' + digits + 'ch'}>
    ${f.hunks.map((h, i) => html`<div class="dv-h" key=${i}><${HunkHead} header=${h.header} />
      ${h.lines.map((l, j) => l.type === 'note'
        ? html`<div class="dv-row is-note" key=${j}><span class="dv-ln"></span><span class="dv-ln"></span><span class="dv-sg"></span><code class="dv-code">${l.text}</code></div>`
        : html`<div class=${'dv-row is-' + l.type} key=${j}>
          <span class="dv-ln" data-n=${l.old == null ? '' : l.old}></span><span class="dv-ln" data-n=${l.new == null ? '' : l.new}></span>
          <span class="dv-sg">${l.type === 'add' ? '+' : l.type === 'del' ? '−' : ' '}</span><${Code} line=${l} lang=${lang} span=${words[i][j]} /></div>`)}
    </div>`)}
  </div></div>`;
}

// Quiet ↑ ↓ in a file's sticky header: the previous / next file, without folding this one
function FileNav({ onPrev, onNext }) {
  const stop = (e) => e.stopPropagation();
  // aria-disabled, not disabled: a click on an end arrow must still stop here instead of folding the file
  const b = (cls, label, title, on) => html`<button type="button" class=${cx('dv-fnav-b', cls, !on && 'is-off')} title=${title} aria-label=${title}
    aria-disabled=${on ? null : 'true'}
    onClick=${(e) => { e.stopPropagation(); if (on) on(); }} onKeyDown=${stop}>${label}</button>`;
  return html`<span class="dv-fnav">${b('dv-fnav-prev', '↑', 'Previous file', onPrev)}${b('dv-fnav-next', '↓', 'Next file', onNext)}</span>`;
}

function File({ f, open, onToggle, onPrev, onNext, onAsk, nav }) {
  const n = lineCount(f);
  return html`<section class=${cx('dv-file', !open && 'is-collapsed')} data-path=${f.path}>
    <header class="dv-file-h" role="button" tabindex="0" aria-expanded=${String(open)} title=${open ? 'Collapse this file' : 'Expand this file'}
      onClick=${onToggle} onKeyDown=${(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onToggle(); } }}>
      <span class="dv-chev" aria-hidden="true">${open ? '▾' : '▸'}</span>
      <${Badge} status=${f.status} />
      <${PathLabel} path=${f.path} />
      ${f.status === 'renamed' && f.old_path && f.old_path !== f.path ? html`<span class="dv-from" title=${'from ' + f.old_path}>← ${splitPath(f.old_path)[1]}</span>` : null}
      <span class="dv-fstat">${f.binary ? html`<span class="dv-muted">binary</span>` : html`<${Stat} a=${f.added} d=${f.deleted} />`}</span>
      ${onAsk ? html`<button type="button" class="dv-ask" data-act="ask-buddy" title="Ask Buddy about this file" onClick=${(e) => { e.stopPropagation(); onAsk(f.path); }}>?</button>` : null}
      ${nav ? html`<${FileNav} onPrev=${onPrev} onNext=${onNext} />` : null}
    </header>
    ${open ? html`<${FileBody} f=${f} />` : !f.binary && n > LARGE ? html`<button type="button" class="dv-more" onClick=${onToggle}>Show ${n} diff lines</button>` : null}
  </section>`;
}

// The diff sources in picker order: '' (the task total), then each step that changed something
export const sourceOrder = (items) => [''].concat((items || []).map((i) => i.item));
// The source one step before (dir -1) or after (dir 1) `source`, cycling through sourceOrder
export function stepSource(items, source, dir) {
  const order = sourceOrder(items);
  const at = Math.max(0, order.indexOf(source || ''));
  return order[(at + dir + order.length) % order.length];
}
const sourceTitle = (items, src) => {
  if (!src) return 'Task total';
  const it = (items || []).find((i) => i.item === src);
  return (it && (it.title || it.item)) || src;
};


// ---- Tier 2: the one quiet nav row (docs/design/inspector-toolbar.md) ---------------------------------------
const ico = (cls, ...d) => html`<svg class=${cls || null} viewBox="0 0 24 24" aria-hidden="true">${d.map((p) => html`<path d=${p} />`)}</svg>`;
const I = {
  chev: ['M7 10l5 5 5-5'], prev: ['M14.5 6.5L9 12l5.5 5.5'], next: ['M9.5 6.5L15 12l-5.5 5.5'],
  up: ['M12 18.5V6', 'M6.5 11.5L12 6l5.5 5.5'], down: ['M12 5.5V18', 'M6.5 12.5L12 18l5.5-5.5'],
  all: ['M4 5v5h5', 'M5 15a7.5 7.5 0 102-7.8L4 10'], check: ['M5 12.5l4.5 4.5L19 7.5'],
  fold: ['M8 4.5l4 4 4-4', 'M8 19.5l4-4 4 4'], unfold: ['M8 8.5l4-4 4 4', 'M8 15.5l4 4 4-4'],
};
const dots = html`<svg viewBox="0 0 24 24" aria-hidden="true"><g fill="currentColor" stroke="none"><circle cx="5.5" cy="12" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="18.5" cy="12" r="1.6"/></g></svg>`;
const statText = (files, data) => plural(files.length, 'file') + ' +' + ((data && data.added) || 0) + ' −' + ((data && data.deleted) || 0);
const Kbd = ({ k }) => html`<span class="kbd">${k}</span>`;

// Draw `content` into `host` (#inspector-sub's Changes slot, which only this draws into) as its own Preact
// root: a portal without preact/compat. The owner's unmount (renderChanges' clear) empties it again.
function Portal({ host, content }) {
  useLayoutEffect(() => { render(content || null, host); });
  useLayoutEffect(() => () => render(null, host), [host]);
  return null;
}

// The row: [picker ……] [‹][›] [All changes] [↑][n/N][↓] [stat] [⋯]. Every control is an .icon-btn, the
// picker a .project-pick, both popovers .menu-wrap > .menu; nothing here is boxed. Nothing at all (the slot
// stays empty and Tier 2 hides) when there are neither files nor steps to pick.
export function DvSub({ steps, source, files, cur, data, wrap, allOpen, menu, onPick, onFile, onMenu, onWrap, onFold }) {
  if (!files.length && !steps.length) return null;
  const prevSrc = stepSource(steps, source, -1), nextSrc = stepSource(steps, source, 1);
  const stat = files.length ? statText(files, data) : '';
  const where = data && WHERE[data.source] ? WHERE[data.source] + (data.source === 'commit' && data.commit ? ' ' + String(data.commit).slice(0, 8)
    : data.source !== 'run' && data.branch ? ' · ' + data.branch : '') : '';
  const shared = !!(data && data.shared);
  const btn = (cls, path, title, onClick, disabled) => html`<button type="button" class=${'icon-btn ' + cls} title=${title} aria-label=${title}
    disabled=${!!disabled} onClick=${onClick}>${ico(null, ...I[path])}</button>`;
  return html`
    <label class="project-pick sub-pick" title=${'Diff source: ' + sourceTitle(steps, source)}>
      <span class="sub-pick-t">${sourceTitle(steps, source)}</span>${ico(null, ...I.chev)}
      <select aria-label="Diff source" value=${source || ''} onChange=${(e) => onPick(e.target.value)}>
        <option value="" selected=${!source}>Task total</option>
        ${steps.map((i) => html`<option key=${i.item} value=${i.item} selected=${source === i.item}>${i.title || i.item}  +${i.added} −${i.deleted}</option>`)}
      </select>
    </label>
    ${steps.length ? html`
      ${btn('sub-src-prev', 'prev', 'Previous diff: ' + sourceTitle(steps, prevSrc) + ' (,)', () => onPick(prevSrc))}
      ${btn('sub-src-next', 'next', 'Next diff: ' + sourceTitle(steps, nextSrc) + ' (.)', () => onPick(nextSrc))}` : null}
    ${source ? html`<button type="button" class="sub-ghost sub-all" title="Back to the task total: every step's changes" aria-label="All changes"
      onClick=${() => onPick('')}>${ico('sub-all-i', ...I.all)}<span class="sub-all-t">All changes</span></button>` : null}
    ${files.length > 1 ? html`<span class="sub-sep" aria-hidden="true"></span>
      ${btn('sub-file-prev', 'up', 'Previous file (k)', () => onFile(cur - 1), cur <= 0)}
      <span class="menu-wrap sub-pop">
        <button type="button" class=${cx('sub-count', menu === 'jump' && 'is-open')} aria-haspopup="menu" aria-expanded=${String(menu === 'jump')}
          title=${files[cur].path + ' · ' + stat + ' · jump to a file'} onClick=${() => onMenu('jump')}>${cur + 1} / ${files.length}</button>
        ${menu === 'jump' ? html`<div class="menu sub-menu sub-jump" role="menu" aria-label="Changed files">
          <div class="menu-label sub-head"><span>${stat}</span><span class="sub-keys"><${Kbd} k="k" /><${Kbd} k="j" /></span></div>
          ${files.map((f, i) => {
            const [dir, name] = splitPath(f.path);
            return html`<button type="button" key=${f.path} role="menuitemradio" aria-checked=${String(i === cur)} data-path=${f.path} title=${f.path}
              class=${cx('menu-item sub-jf', i === cur && 'is-active')} onClick=${() => onFile(i, true)}>
              ${ico('check', ...I.check)}<${Badge} status=${f.status} />
              <span class="sub-jf-p"><b>${name}</b>${dir ? html`<span class="sub-jf-d">${dir}</span>` : null}</span>
              ${f.binary ? html`<span class="dv-muted">bin</span>` : html`<${Stat} a=${f.added} d=${f.deleted} />`}</button>`;
          })}
        </div>` : null}
      </span>
      ${btn('sub-file-next', 'down', 'Next file (j)', () => onFile(cur + 1), cur >= files.length - 1)}` : null}
    ${stat ? html`<span class="sub-stat" aria-hidden="true"><b>${plural(files.length, 'file')}</b><${Stat} a=${data.added} d=${data.deleted} /></span>` : null}
    ${files.length || shared ? html`<span class="menu-wrap sub-pop">
      <button type="button" class=${cx('icon-btn sub-more', menu === 'more' && 'is-open')} aria-haspopup="menu" aria-expanded=${String(menu === 'more')}
        title=${shared ? 'More · shared worktree: this diff may include another step\'s edits' : 'More: wrap, fold, where this diff was read'}
        aria-label="More diff options" onClick=${() => onMenu('more')}>${dots}${shared ? html`<span class="sub-dot" aria-hidden="true"></span>` : null}</button>
      ${menu === 'more' ? html`<div class="menu sub-menu sub-more-menu" role="menu">
        ${shared ? html`<div class="sub-shared" role="note"><b>Shared worktree</b> · another step ran in this worktree at the same time; this diff may include its edits.</div>` : null}
        ${where ? html`<div class="menu-label sub-where" title="Where this diff was read">Read from: ${where}</div>` : null}
        <button type="button" class=${cx('menu-item sub-wrap', wrap && 'is-active')} role="menuitemcheckbox" aria-checked=${String(wrap)}
          onClick=${onWrap}>${ico('check', ...I.check)}<span>Wrap long lines</span></button>
        ${files.length ? html`<button type="button" class="menu-item sub-fold-all" role="menuitem" onClick=${onFold}>
          ${ico('icon', ...(allOpen ? I.fold : I.unfold))}<span>${allOpen ? 'Collapse all' : 'Expand all'}</span></button>` : null}
        <div class="menu-sep"></div>
        <div class="menu-label sub-keys"><${Kbd} k="," /><${Kbd} k="." /> step · <${Kbd} k="k" /><${Kbd} k="j" /> file · <${Kbd} k="Esc" /> close</div>
      </div>` : null}
    </span>` : null}`;
}

// The mounted Diff's key actions (one Changes tab at a time); the page's keydown handler calls changesKey
let keyTarget = null;
// j / k: next / previous file, . / ,: next / previous step, Escape: close an open popover. True when handled.
export function changesKey(key) { return !!(keyTarget && keyTarget.key(key)); }
export function changesMenuOpen() { return !!(keyTarget && keyTarget.open()); }

export function Diff({ delivery, data, items, source, focus, taskId, sub, onPick, onFocus, onAsk }) {
  const body = useRef(null);
  const root = useRef(null);
  const quiet = useRef(0);   // until then, scrolling does not move the active file (a jump is settling)
  const [active, setActive] = useState(0);
  const [menu, setMenu] = useState(null);   // the open popover: 'jump' (the file list), 'more' (⋯) or null
  const wrap = expand.get('diff-wrap') !== false;   // on by default: the diff reads top-down, no horizontal scroll
  const files = (data && !data.loading && !data.error && data.files) || [];
  const allOpen = files.length > 0 && files.every((f) => isOpen(taskId, source, f));
  const cur = Math.min(active, Math.max(0, files.length - 1));
  const steps = items || [];

  // Scroll a file's header to the top of the diff scroll (expanding it first); it becomes the active file
  const jump = (path) => {
    const at = files.findIndex((f) => f.path === path);
    if (at >= 0) setActive(at);
    quiet.current = Date.now() + 250;
    expand.set(foldKey(taskId, source, path), true);
    nextFrame(() => {
      const sc = body.current;
      const el = sc && [...sc.querySelectorAll('.dv-file')].find((s) => s.dataset.path === path);
      if (el) sc.scrollTop += el.getBoundingClientRect().top - sc.getBoundingClientRect().top;
    });
    if (onFocus) onFocus(path);
  };
  const jumpTo = (i) => { if (i >= 0 && i < files.length) jump(files[i].path); };
  // Reading along: the active file is the last one whose header has reached the top of the scroll
  const ticking = useRef(false);
  const onScroll = () => {
    if (ticking.current || Date.now() < quiet.current) return;
    ticking.current = true;
    nextFrame(() => {
      ticking.current = false;
      const sc = body.current;
      if (!sc) return;
      const top = sc.getBoundingClientRect().top + 8;
      const els = [...sc.querySelectorAll('.dv-file')];
      let at = 0;
      els.forEach((el, i) => { if (el.getBoundingClientRect().top <= top) at = i; });
      if (sc.scrollTop <= 0) at = 0;
      setActive(at);
    });
  };
  // A new source starts at its top, on its first file
  const first = useRef(true);
  useEffect(() => {
    if (first.current) { first.current = false; return; }
    if (body.current) body.current.scrollTop = 0;
    setActive(0);
  }, [source]);
  const seq = focus && focus.seq, fpath = focus && focus.path;
  useEffect(() => {
    if (fpath && files.some((f) => f.path === fpath)) jump(fpath);
  }, [seq, fpath, files.length]);

  const pick = (src) => {
    if (body.current) body.current.scrollTop = 0;
    setActive(0); setMenu(null);
    onPick(src);
  };
  const toggleMenu = (m) => setMenu(menu === m ? null : m);
  // A popover closes on a pick (below), on Esc (changesKey) and on a press anywhere outside it
  useEffect(() => {
    if (!menu) return undefined;
    const down = (e) => { if (!(e.target && e.target.closest && e.target.closest('.sub-pop'))) setMenu(null); };
    document.addEventListener('mousedown', down);
    return () => document.removeEventListener('mousedown', down);
  }, [menu]);
  // The file list opens on the active file
  useEffect(() => {
    if (menu !== 'jump') return;
    const el = (sub || root.current) && (sub || root.current).querySelector('.sub-jf.is-active');
    if (el && el.scrollIntoView) el.scrollIntoView({ block: 'nearest' });
  }, [menu]);

  const keys = useRef({});
  keys.current.open = () => !!menu;
  keys.current.key = (k) => {
    if (k === 'Escape') { if (!menu) return false; setMenu(null); return true; }
    if ((k === 'j' || k === 'k') && files.length > 1) { jumpTo(cur + (k === 'j' ? 1 : -1)); return true; }
    if ((k === ',' || k === '.') && steps.length) { pick(stepSource(steps, source, k === '.' ? 1 : -1)); return true; }
    return false;
  };
  useLayoutEffect(() => {
    keyTarget = keys.current;
    return () => { if (keyTarget === keys.current) keyTarget = null; };
  }, []);

  const row = html`<${DvSub} steps=${steps} source=${source} files=${files} cur=${cur} data=${data} wrap=${wrap} allOpen=${allOpen} menu=${menu}
    onPick=${pick} onMenu=${toggleMenu} onFile=${(i, close) => { if (close) setMenu(null); jumpTo(i); }}
    onWrap=${() => { setMenu(null); expand.set('diff-wrap', !wrap); }}
    onFold=${() => { setMenu(null); files.forEach((f) => expand.set(foldKey(taskId, source, f.path), !allOpen)); }} />`;

  let content;
  if (!data || data.loading) content = html`<div class="dv-note">Loading…</div>`;
  else if (data.error) content = html`<div class="dv-note is-err">${data.error}</div>`;
  else if (!files.length) {
    content = html`<div class="dv-note">${!source && data.source === 'none'
      ? steps.length ? 'No task-level diff (the task has no worktree). Pick a step above to see its run.' : 'No changes'
      : 'No changes'}</div>`;
  } else {
    content = files.map((f, i) => {
      const open = isOpen(taskId, source, f);
      return html`<${File} key=${f.path} f=${f} open=${open} onToggle=${() => expand.set(foldKey(taskId, source, f.path), !open)}
        onAsk=${onAsk} nav=${files.length > 1} onPrev=${i > 0 ? () => jumpTo(i - 1) : null} onNext=${i < files.length - 1 ? () => jumpTo(i + 1) : null} />`;
    });
  }
  // On the page the row goes into #inspector-sub (Tier 2); drawn alone (no host) it leads the view
  return html`<div class=${cx('dv', wrap && 'is-wrap')} ref=${root}>
    ${sub ? html`<${Portal} host=${sub} content=${row} />` : html`<div class="sub-inline">${row}</div>`}
    <div class="dv-body" ref=${body} onScroll=${onScroll}>${delivery ? html`<${ChangesCard} key=${taskId} model=${delivery} />` : null}${content}</div>
  </div>`;
}

// Git actions for the task total, above its file diffs.
function ChangesCard({ model: m }) {
  const [armed, setArmed] = useState(null);   // 'commit' | 'merge' | null
  const [msg, setMsg] = useState(m.defaultMessage || '');
  const [drafting, setDrafting] = useState(false);
  const [draftNote, setDraftNote] = useState('');
  const edited = useRef(false);   // the person typed: a late draft must not overwrite it
  const draftSeq = useRef(0);     // only the newest request may answer
  const [busyAct, setBusyAct] = useState(''); // '' | 'commit' | 'merge'
  const [lastResult, setLastResult] = useState(null);
  const [err, setErr] = useState('');
  const busy = !!busyAct;
  const needsMessage = armed === 'commit' || (armed === 'merge' && m.dirty);

  // Ask for a drafted message; ``force`` (Redraft) replaces what the person typed before the click.
  const requestDraft = async (force) => {
    if (!m.onDraft) return;
    if (force) edited.current = false;
    const seq = ++draftSeq.current;
    setDrafting(true);
    setDraftNote('');
    let res = null;
    try { res = await m.onDraft(); } catch (e) { res = { ok: false, error: String((e && e.message) || e) }; }
    if (seq !== draftSeq.current) return;
    setDrafting(false);
    const ok = !!(res && res.ok !== false && res.message);
    if (!edited.current) setMsg(ok ? res.message : m.defaultMessage || '');
    const why = (res && res.error) || '';
    setDraftNote(!ok || why ? 'Drafting failed, using a basic message' + (why ? ': ' + why : '') : '');
  };

  const runAction = async (act, commitMsg) => {
    if (busy) return;
    setErr('');
    setBusyAct(act);
    try {
      const fn = act === 'commit' ? m.onCommit : m.onMerge;
      const res = fn ? await fn(commitMsg) : null;
      if (res && res.ok === false) {
        setErr(res.error || ('Failed to ' + act));
      } else {
        setArmed(null);
        edited.current = false;   // the text was used: the next drawer drafts afresh
        draftSeq.current += 1;
        setDrafting(false);
        if (act === 'commit') {
          setLastResult({ kind: 'commit', commit: (res && res.commit) || '', branch: (res && res.branch) || m.branch, message: (res && res.message) || commitMsg || '' });
        } else if (act === 'merge') {
          setLastResult({ kind: 'merge', commit: (res && res.commit) || '', branch: (res && res.branch) || m.branch, base: (res && res.base) || m.base });
        }
      }
    } catch (e) {
      setErr(String((e && e.message) || e || 'Action failed'));
    } finally {
      setBusyAct('');
    }
  };

  const onArm = (act) => {
    if (busy) return;
    setErr('');
    const next = armed === act ? null : act;
    setArmed(next);
    // switching between Commit and Merge keeps the draft already there
    if (next && (next === 'commit' || m.dirty) && !needsMessage && !edited.current) {
      requestDraft(false);
    }
  };

  const confirmArm = () => {
    if (!armed || busy) return;
    const trimmed = String(msg || '').trim();
    if (needsMessage && !trimmed) { setErr('Enter a commit message first.'); return; }
    runAction(armed, trimmed);
  };

  const processingText = busyAct === 'merge' ? 'Merging ' + (m.branch || 'branch') + ' into ' + (m.base || 'main') + '…'
    : 'Committing changes' + (m.branch ? ' on ' + m.branch : '') + '…';

  const showCommitResult = !busy && !m.merged && lastResult && lastResult.kind === 'commit';
  const showMergeResult = !busy && (m.merged || (lastResult && lastResult.kind === 'merge'));
  const mergedSha = String((lastResult && lastResult.commit) || m.commit || '').slice(0, 7);
  const tone = busy ? 'processing' : m.merged || showMergeResult ? 'merged' : m.tone || 'ready';
  // a card that already reads "Merged into main" carries branch and sha in its subtitle
  const showMergeStrip = showMergeResult && !m.merged;

  return html`<section class=${cx('dlv-card', 'cmp-strip', 'is-delivery', 'is-' + tone)} data-changes-card=${m.taskId || ''}>
    <div class="dlv-head cmp-strip-head">
      <span class=${cx('dlv-glyph', 'is-' + tone)} aria-hidden="true">
        ${busy ? html`<${Icon} name="dots" />` : tone === 'attention' ? '!' : '✓'}
      </span>
      <div class="dlv-main">
        <div class="dlv-title-row">
          <span class="dlv-title cmp-strip-t">${m.headline || m.text || 'All steps finished'}</span>
          ${m.review ? html`<span class=${cx('msg-chip', m.review.cls)} title=${m.review.tip || null}>${m.review.label}</span>` : null}

        </div>
        ${m.subtitle ? html`<div class="dlv-sub">${m.subtitle}</div>` : null}
      </div>
      <div class="dlv-actions">
        ${m.canCommit ? html`<button type="button" data-act="commit" disabled=${busy}
          class=${cx('cmp-btn', m.primaryAct === 'commit' && 'is-primary', armed === 'commit' && 'is-active')} onClick=${() => onArm('commit')}>Commit</button>` : null}
        ${m.canMerge ? html`<button type="button" data-act="merge" disabled=${busy}
          class=${cx('cmp-btn', m.primaryAct === 'merge' && 'is-primary', armed === 'merge' && 'is-active')} onClick=${() => onArm('merge')}>Merge</button>` : null}
      </div>
    </div>

    ${busy ? html`<div class="dlv-status is-processing" data-dlv-processing=${busyAct} role="status">
      <${Icon} name="dots" />
      <span>${processingText}</span>
    </div>` : null}

    ${!busy && err ? html`<div class="dlv-status is-error" role="alert">
      <span class="dlv-err-ic" aria-hidden="true">✕</span>
      <span class="dlv-err-t">${err}</span>
      <button type="button" class="cmp-btn is-ghost" onClick=${() => setErr('')}>Dismiss</button>
    </div>` : null}

    ${showCommitResult ? html`<div class="dlv-status is-result" data-dlv-result="commit">
      <span class="dlv-ok-ic" aria-hidden="true">✓</span>
      <span>Committed ${lastResult.commit ? html`<code>${String(lastResult.commit).slice(0, 7)}</code>` : null}${lastResult.branch ? ' on ' + lastResult.branch : ''}${lastResult.message ? ' — ' + String(lastResult.message).split('\n')[0] : ''}</span>
    </div>` : null}

    ${showMergeStrip ? html`<div class="dlv-status is-result" data-dlv-result="merge">
      <span class="dlv-ok-ic" aria-hidden="true">✓</span>
      <span>Merged ${m.branch ? html`<code>${m.branch}</code> into ` : ''}<code>${m.base || 'main'}</code>${mergedSha ? html` · <code>${mergedSha}</code>` : null}</span>
    </div>` : null}

    ${!busy && armed ? html`<div class="dlv-drawer cmp-strip-confirm" data-armed=${armed}>
      ${needsMessage ? html`<div class="dlv-form">
        <label class="dlv-drawer-l">${armed === 'merge'
          ? 'Stage uncommitted changes, commit, and merge ' + (m.branch || 'branch') + ' into ' + (m.base || 'main') + ':'
          : 'Stage and commit all changes' + (m.branch ? ' on ' + m.branch : '') + ':'}</label>
        <div class="dlv-form-row">
          <textarea class="dlv-msg-in" name="commit_message" rows="5" value=${msg} placeholder=${drafting ? 'Drafting commit message…' : 'Commit message…'}
            onInput=${(e) => { edited.current = true; setMsg(e.target.value); }}
            onKeyDown=${(e) => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); confirmArm(); } else if (e.key === 'Escape') { e.preventDefault(); setArmed(null); } }}></textarea>
        </div>
        ${drafting ? html`<div class="dlv-draft" data-dlv-draft="loading" role="status"><${Icon} name="dots" /> Drafting commit message…</div>`
          : draftNote ? html`<div class="dlv-draft" data-dlv-draft="error">${draftNote}</div>` : null}
        <div class="dlv-form-row">
          <button type="button" data-act="confirm" class="cmp-btn is-primary" disabled=${!String(msg || '').trim()} onClick=${confirmArm}>
            ${armed === 'merge' ? 'Commit & Merge' : 'Commit'}</button>
          <button type="button" data-act="cancel" class="cmp-btn is-ghost" onClick=${() => setArmed(null)}>Cancel</button>
          ${m.onDraft ? html`<button type="button" data-act="redraft" class="cmp-btn is-ghost" disabled=${drafting} onClick=${() => requestDraft(true)}>Redraft</button>` : null}
          <span class="cmp-gap"></span>
          <span class="dlv-hint">⌘/Ctrl+Enter to confirm · Esc to cancel</span>
        </div>
      </div>` : html`<div class="dlv-confirm-row">
        <span>Merge <code>${m.branch || 'branch'}</code> into <code>${m.base || 'main'}</code> and remove worktree?</span>
        <span class="cmp-gap"></span>
        <button type="button" data-act="confirm" class="cmp-btn is-primary" onClick=${confirmArm}>Merge into ${m.base || 'main'}</button>
        <button type="button" data-act="cancel" class="cmp-btn is-ghost" onClick=${() => setArmed(null)}>Cancel</button>
      </div>`}
    </div>` : null}

  </section>`;
}
