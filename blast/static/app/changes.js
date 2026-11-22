// The right panel's Changes tab: ONE diff view (docs/design/step-outputs-and-diff.md). A header bar (source
// picker: the task total or one step's run, with ‹ › to step through the sources and "All changes" back to the
// total; N files +A −D, where the diff was read; ↑ n / N ↓ to step through the files, Collapse/Expand all, Wrap
// (on by default: no horizontal scroll), Wide), a compact file-jump strip (the active file marked), then every
// file's hunks in one continuous scroll — no per-file click.
// Each file has a sticky header (muted dir/ + bold name, status badge, +A −D, chevron) and rows with two
// line-number gutters (old | new), a sign column and the code, highlighted per line with window.hljs when the
// file is expanded. Large (> LARGE lines) and binary files start collapsed.
//
// Diff props: { data ({loading}|{error}|/api/diff payload), items ([{item, title, files, added, deleted}]),
//   source ('' = task total, else an item key), focus ({ path, seq }: scroll to and expand that file once per seq),
//   wide (the panel is in its wide state), taskId, onPick(source), onFocus(path), onWide() }
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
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

function File({ f, open, onToggle, onPrev, onNext, nav }) {
  const n = lineCount(f);
  return html`<section class=${cx('dv-file', !open && 'is-collapsed')} data-path=${f.path}>
    <header class="dv-file-h" role="button" tabindex="0" aria-expanded=${String(open)} title=${open ? 'Collapse this file' : 'Expand this file'}
      onClick=${onToggle} onKeyDown=${(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onToggle(); } }}>
      <span class="dv-chev" aria-hidden="true">${open ? '▾' : '▸'}</span>
      <${Badge} status=${f.status} />
      <${PathLabel} path=${f.path} />
      ${f.status === 'renamed' && f.old_path && f.old_path !== f.path ? html`<span class="dv-from" title=${'from ' + f.old_path}>← ${splitPath(f.old_path)[1]}</span>` : null}
      <span class="dv-fstat">${f.binary ? html`<span class="dv-muted">binary</span>` : html`<${Stat} a=${f.added} d=${f.deleted} />`}</span>
      ${nav ? html`<${FileNav} onPrev=${onPrev} onNext=${onNext} />` : null}
    </header>
    ${open ? html`<${FileBody} f=${f} />` : !f.binary && n > LARGE ? html`<button type="button" class="dv-more" onClick=${onToggle}>Show ${n} diff lines</button>` : null}
  </section>`;
}

export const JUMP_OPEN_MAX = 6;   // file lists longer than this start folded, so the diff starts near the top

const jumpKey = (taskId) => 'diff-jump:' + (taskId || '');
const jumpFolded = (taskId, files) => { const v = expand.get(jumpKey(taskId)); return v === undefined ? files.length > JUMP_OPEN_MAX : v === true; };

function Jump({ files, taskId, active, onJump }) {
  const k = jumpKey(taskId);
  const folded = jumpFolded(taskId, files);
  return html`<nav class=${cx('dv-jump', folded && 'is-folded')} aria-label="Changed files">
    <button type="button" class="dv-jump-t" aria-expanded=${String(!folded)} onClick=${() => expand.set(k, !folded)}>
      <span aria-hidden="true">${folded ? '▸' : '▾'}</span>${plural(files.length, 'file')}${folded ? html`<span class="dv-jump-hint"> · jump to file</span>` : null}</button>
    ${folded ? null : html`<ul>${files.map((f, i) => html`<li key=${f.path}>
      <a href="#" class=${cx('dv-jump-f', i === active && 'is-active')} data-path=${f.path} title=${'Go to ' + f.path}
        aria-current=${i === active ? 'true' : null}
        onClick=${(e) => { e.preventDefault(); onJump(f.path); }}><${Badge} status=${f.status} /><${PathLabel} path=${f.path} />
        ${f.binary ? html`<span class="dv-muted">bin</span>` : html`<${Stat} a=${f.added} d=${f.deleted} />`}</a></li>`)}</ul>`}
  </nav>`;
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

export function Diff({ data, items, source, focus, wide, taskId, onPick, onFocus, onWide }) {
  const body = useRef(null);
  const quiet = useRef(0);   // until then, scrolling does not move the active file (a jump is settling)
  const [active, setActive] = useState(0);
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
    setActive(0);
    onPick(src);
  };
  const picker = html`<select class="dv-pick" aria-label="Diff source" value=${source || ''} onChange=${(e) => pick(e.target.value)}>
    <option value="" selected=${!source}>Task total</option>
    ${steps.map((i) => html`<option key=${i.item} value=${i.item} selected=${source === i.item}>${i.title || i.item}  +${i.added} −${i.deleted}</option>`)}
  </select>`;
  const where = data && WHERE[data.source] ? WHERE[data.source] + (data.source === 'commit' && data.commit ? ' ' + String(data.commit).slice(0, 8)
    : data.source !== 'run' && data.branch ? ' · ' + data.branch : '') : '';
  const btn = (cls, label, title, on, onClick, disabled) => html`<button type="button" class=${cx('dv-btn', cls, on && 'is-on')} title=${title}
    aria-label=${title} aria-pressed=${on == null ? null : String(!!on)} disabled=${!!disabled} onClick=${onClick}>${label}</button>`;
  const prevSrc = stepSource(steps, source, -1), nextSrc = stepSource(steps, source, 1);
  const srcNav = steps.length ? html`<span class="dv-nav dv-src-nav">
    ${btn('dv-nav-b dv-src-prev', '‹', 'Previous diff: ' + sourceTitle(steps, prevSrc), null, () => pick(prevSrc))}
    ${btn('dv-nav-b dv-src-next', '›', 'Next diff: ' + sourceTitle(steps, nextSrc), null, () => pick(nextSrc))}</span>` : null;
  const toAll = source ? html`<button type="button" class="dv-pill dv-all" title="Back to the task total: every step's changes" onClick=${() => pick('')}>All changes</button>` : null;
  const fileNav = files.length > 1 ? html`<span class="dv-nav dv-file-nav">
    ${btn('dv-nav-b dv-file-prev', '↑', 'Previous file', null, () => jumpTo(cur - 1), cur <= 0)}
    <button type="button" class="dv-btn dv-file-count" title=${files[cur].path + ' · show or hide the file list'}
      aria-expanded=${String(!jumpFolded(taskId, files))} onClick=${() => expand.set(jumpKey(taskId), !jumpFolded(taskId, files))}>${cur + 1} / ${files.length}</button>
    ${btn('dv-nav-b dv-file-next', '↓', 'Next file', null, () => jumpTo(cur + 1), cur >= files.length - 1)}</span>` : null;
  const bar = html`<div class="dv-bar">
    <div class="dv-bar-r1">${picker}${srcNav}${toAll}
      ${files.length ? html`<span class="dv-sum"><b>${plural(files.length, 'file')}</b> <${Stat} a=${data.added} d=${data.deleted} /></span>` : null}
      ${where ? html`<span class="dv-pill" title="Where this diff was read">${where}</span>` : null}</div>
    <div class="dv-bar-r2">
      ${fileNav}
      ${btn('dv-fold-all', allOpen ? 'Collapse all' : 'Expand all', allOpen ? 'Collapse every file' : 'Expand every file', null,
        () => files.forEach((f) => expand.set(foldKey(taskId, source, f.path), !allOpen)))}
      ${btn('dv-wrap', 'Wrap', wrap ? 'Long lines wrap; click to scroll them sideways instead' : 'Soft-wrap long lines', wrap, () => expand.set('diff-wrap', !wrap))}
      ${btn('dv-wide', 'Wide', 'Widen the panel for reading', wide, () => onWide && onWide())}
    </div>
    ${data && data.shared ? html`<div class="dv-shared" role="note"><b>Shared worktree</b> · another step ran in this worktree at the same time; this diff may include its edits.</div>` : null}
  </div>`;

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
        nav=${files.length > 1} onPrev=${i > 0 ? () => jumpTo(i - 1) : null} onNext=${i < files.length - 1 ? () => jumpTo(i + 1) : null} />`;
    });
  }
  return html`<div class=${cx('dv', wrap && 'is-wrap')}>
    ${bar}
    ${files.length > 1 ? html`<${Jump} files=${files} taskId=${taskId} active=${cur} onJump=${jump} />` : null}
    <div class="dv-body" ref=${body} onScroll=${onScroll}>${content}</div>
  </div>`;
}
