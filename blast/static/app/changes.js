// The right panel's Changes tab: ONE diff view (docs/design/step-outputs-and-diff.md). A header bar (source
// picker: the task total or one step's run, N files +A −D, where the diff was read, Collapse/Expand all, Wrap,
// Wide), a compact file-jump strip, then every file's hunks in one continuous scroll — no per-file click.
// Each file has a sticky header (muted dir/ + bold name, status badge, +A −D, chevron) and rows with two
// line-number gutters (old | new), a sign column and the code, highlighted per line with window.hljs when the
// file is expanded. Large (> LARGE lines) and binary files start collapsed.
//
// Diff props: { data ({loading}|{error}|/api/diff payload), items ([{item, title, files, added, deleted}]),
//   source ('' = task total, else an item key), focus ({ path, seq }: scroll to and expand that file once per seq),
//   wide (the panel is in its wide state), taskId, onPick(source), onFocus(path), onWide() }
import { useEffect, useMemo, useRef } from 'preact/hooks';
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

function Code({ line, lang }) {
  const markup = hl(typeof window !== 'undefined' ? window.hljs : null, lang, line.text);
  return markup != null
    ? html`<code class="dv-code" dangerouslySetInnerHTML=${{ __html: markup }}></code>`
    : html`<code class="dv-code">${line.text || ' '}</code>`;
}

function FileBody({ f }) {
  const lang = langOf(f.path);
  // widest line number decides the gutter width, so both gutters line up across hunks
  const max = useMemo(() => (f.hunks || []).reduce((m, h) => h.lines.reduce((n, l) => Math.max(n, l.old || 0, l.new || 0), m), 0), [f]);
  const digits = Math.max(2, String(max).length);
  if (f.binary) return html`<div class="dv-note">Binary file — no text diff</div>`;
  if (!(f.hunks || []).length) return html`<div class="dv-note">${f.status === 'renamed' ? 'Renamed without changes' : 'No text changes'}</div>`;
  return html`<div class="dv-scroll"><div class="dv-lines" style=${'--dv-ln: ' + digits + 'ch'}>
    ${f.hunks.map((h, i) => html`<div class="dv-h" key=${i}><${HunkHead} header=${h.header} />
      ${h.lines.map((l, j) => l.type === 'note'
        ? html`<div class="dv-row is-note" key=${j}><span class="dv-ln"></span><span class="dv-ln"></span><span class="dv-sg"></span><code class="dv-code">${l.text}</code></div>`
        : html`<div class=${'dv-row is-' + l.type} key=${j}>
          <span class="dv-ln" data-n=${l.old == null ? '' : l.old}></span><span class="dv-ln" data-n=${l.new == null ? '' : l.new}></span>
          <span class="dv-sg">${l.type === 'add' ? '+' : l.type === 'del' ? '−' : ' '}</span><${Code} line=${l} lang=${lang} /></div>`)}
    </div>`)}
  </div></div>`;
}

function File({ f, open, onToggle }) {
  const n = lineCount(f);
  return html`<section class=${cx('dv-file', !open && 'is-collapsed')} data-path=${f.path}>
    <header class="dv-file-h" role="button" tabindex="0" aria-expanded=${String(open)} title=${open ? 'Collapse this file' : 'Expand this file'}
      onClick=${onToggle} onKeyDown=${(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onToggle(); } }}>
      <span class="dv-chev" aria-hidden="true">${open ? '▾' : '▸'}</span>
      <${Badge} status=${f.status} />
      <${PathLabel} path=${f.path} />
      ${f.status === 'renamed' && f.old_path && f.old_path !== f.path ? html`<span class="dv-from" title=${'from ' + f.old_path}>← ${splitPath(f.old_path)[1]}</span>` : null}
      <span class="dv-fstat">${f.binary ? html`<span class="dv-muted">binary</span>` : html`<${Stat} a=${f.added} d=${f.deleted} />`}</span>
    </header>
    ${open ? html`<${FileBody} f=${f} />` : !f.binary && n > LARGE ? html`<button type="button" class="dv-more" onClick=${onToggle}>Show ${n} diff lines</button>` : null}
  </section>`;
}

function Jump({ files, taskId, source, onJump }) {
  const k = 'diff-jump:' + (taskId || '');
  const folded = expand.get(k) === true;
  return html`<nav class=${cx('dv-jump', folded && 'is-folded')} aria-label="Changed files">
    <button type="button" class="dv-jump-t" aria-expanded=${String(!folded)} onClick=${() => expand.set(k, !folded)}>
      <span aria-hidden="true">${folded ? '▸' : '▾'}</span>${plural(files.length, 'file')}</button>
    ${folded ? null : html`<ul>${files.map((f) => html`<li key=${f.path}>
      <a href="#" class="dv-jump-f" data-path=${f.path} title=${'Go to ' + f.path}
        onClick=${(e) => { e.preventDefault(); onJump(f.path); }}><${Badge} status=${f.status} /><${PathLabel} path=${f.path} />
        ${f.binary ? html`<span class="dv-muted">bin</span>` : html`<${Stat} a=${f.added} d=${f.deleted} />`}</a></li>`)}</ul>`}
  </nav>`;
}

export function Diff({ data, items, source, focus, wide, taskId, onPick, onFocus, onWide }) {
  const body = useRef(null);
  const wrap = expand.get('diff-wrap') === true;
  const files = (data && !data.loading && !data.error && data.files) || [];
  const allOpen = files.length > 0 && files.every((f) => isOpen(taskId, source, f));

  // Scroll a file's header to the top of the diff scroll (expanding it first)
  const jump = (path) => {
    expand.set(foldKey(taskId, source, path), true);
    nextFrame(() => {
      const sc = body.current;
      const el = sc && [...sc.querySelectorAll('.dv-file')].find((s) => s.dataset.path === path);
      if (el) sc.scrollTop += el.getBoundingClientRect().top - sc.getBoundingClientRect().top;
    });
    if (onFocus) onFocus(path);
  };
  const seq = focus && focus.seq, fpath = focus && focus.path;
  useEffect(() => {
    if (fpath && files.some((f) => f.path === fpath)) jump(fpath);
  }, [seq, fpath, files.length]);

  const picker = html`<select class="dv-pick" aria-label="Diff source" value=${source || ''} onChange=${(e) => onPick(e.target.value)}>
    <option value="" selected=${!source}>Task total</option>
    ${(items || []).map((i) => html`<option key=${i.item} value=${i.item} selected=${source === i.item}>${i.title || i.item}  +${i.added} −${i.deleted}</option>`)}
  </select>`;
  const where = data && WHERE[data.source] ? WHERE[data.source] + (data.source === 'commit' && data.commit ? ' ' + String(data.commit).slice(0, 8)
    : data.source !== 'run' && data.branch ? ' · ' + data.branch : '') : '';
  const btn = (cls, label, title, on, onClick) => html`<button type="button" class=${cx('dv-btn', cls, on && 'is-on')} title=${title}
    aria-pressed=${on == null ? null : String(!!on)} onClick=${onClick}>${label}</button>`;
  const bar = html`<div class="dv-bar">
    <div class="dv-bar-r1">${picker}
      ${files.length ? html`<span class="dv-sum"><b>${plural(files.length, 'file')}</b> <${Stat} a=${data.added} d=${data.deleted} /></span>` : null}
      ${where ? html`<span class="dv-pill" title="Where this diff was read">${where}</span>` : null}</div>
    <div class="dv-bar-r2">
      ${btn('dv-fold-all', allOpen ? 'Collapse all' : 'Expand all', allOpen ? 'Collapse every file' : 'Expand every file', null,
        () => files.forEach((f) => expand.set(foldKey(taskId, source, f.path), !allOpen)))}
      ${btn('dv-wrap', 'Wrap', 'Soft-wrap long lines', wrap, () => expand.set('diff-wrap', !wrap))}
      ${btn('dv-wide', 'Wide', 'Widen the panel for reading', wide, () => onWide && onWide())}
    </div>
    ${data && data.shared ? html`<div class="dv-shared" role="note"><b>Shared worktree</b> · another step ran in this worktree at the same time; this diff may include its edits.</div>` : null}
  </div>`;

  let content;
  if (!data || data.loading) content = html`<div class="dv-note">Loading…</div>`;
  else if (data.error) content = html`<div class="dv-note is-err">${data.error}</div>`;
  else if (!files.length) {
    content = html`<div class="dv-note">${!source && data.source === 'none'
      ? (items || []).length ? 'No task-level diff (the task has no worktree). Pick a step above to see its run.' : 'No changes'
      : 'No changes'}</div>`;
  } else {
    content = files.map((f) => {
      const open = isOpen(taskId, source, f);
      return html`<${File} key=${f.path} f=${f} open=${open} onToggle=${() => expand.set(foldKey(taskId, source, f.path), !open)} />`;
    });
  }
  return html`<div class=${cx('dv', wrap && 'is-wrap')}>
    ${bar}
    ${files.length > 1 ? html`<${Jump} files=${files} taskId=${taskId} source=${source} onJump=${jump} />` : null}
    <div class="dv-body" ref=${body}>${content}</div>
  </div>`;
}
