// The thread: blocks under one `.stream`. Switching task starts a fresh stream.
// blocks: [{ key, kind, model }] drawn by a component, or [{ key, html }] still drawn from markup.
import { h } from 'preact';
import { useState, useEffect, useRef } from 'preact/hooks';
import { html } from './html.js';
import { Block } from './html-bridge.js';
import { Icon } from './icons.js';
import { DaySep, Message, EventRow } from './blocks.js';
import { StoryBlock, AgentCard } from './story.js';
import { NeedsYou } from './right-timeline.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');
const STATUS_MARK = { added: 'A', deleted: 'D', renamed: 'R', modified: 'M' };
function splitPath(p) {
  const s = String(p || ''), i = s.lastIndexOf('/');
  return i < 0 ? { name: s, dir: '' } : { name: s.slice(i + 1), dir: s.slice(0, i) };
}

// Delivery card at the end of the main timeline when all active steps are done and the task waits on the person:
// 1. Attention needed (Review / Commit / Merge / Close) -> 2. Processing (live status) -> 3. Result (committed / merged).
export function ChangesCard({ model: m }) {
  const [open, setOpen] = useState(false);
  const [armed, setArmed] = useState(null);   // 'commit' | 'merge' | null
  const [msg, setMsg] = useState(m.defaultMessage || '');
  const [drafting, setDrafting] = useState(false);
  const [draftNote, setDraftNote] = useState('');
  const edited = useRef(false);   // the person typed: a late draft must not overwrite it
  const draftSeq = useRef(0);     // only the newest request may answer
  const [busyAct, setBusyAct] = useState(''); // '' | 'commit' | 'merge' | 'close' | 'close-direct'
  const [lastResult, setLastResult] = useState(null);
  const [err, setErr] = useState('');
  const prevTask = useRef(m.taskId);

  useEffect(() => {
    if (prevTask.current === m.taskId) return;
    prevTask.current = m.taskId;
    setMsg(m.defaultMessage || '');
    edited.current = false;
    draftSeq.current += 1;
    setDrafting(false);
    setDraftNote('');
    setArmed(null);
    setBusyAct('');
    setLastResult(null);
    setErr('');
  }, [m.taskId]);

  const files = m.files || [];
  const canExpand = files.length > 0;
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
      const fn = act === 'commit' ? m.onCommit : act === 'merge' ? m.onMerge : act === 'close-direct' ? m.onCloseDirect : m.onClose;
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
    if (act === 'review') { m.onReview && m.onReview(); return; }
    if (act === 'close') { runAction('close', ''); return; }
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

  const processingText = busyAct === 'commit' ? 'Committing changes' + (m.branch ? ' on ' + m.branch : '') + '…'
    : busyAct === 'merge' ? 'Merging ' + (m.branch || 'branch') + ' into ' + (m.base || 'main') + '…'
    : busyAct === 'close' && m.closeMode === 'planner' ? 'Asking the planner to close the task…'
    : busyAct === 'close' || busyAct === 'close-direct' ? 'Closing task…' : '';

  const showCommitResult = !busy && !m.merged && lastResult && lastResult.kind === 'commit';
  const showMergeResult = !busy && (m.merged || (lastResult && lastResult.kind === 'merge'));
  const mergedSha = String((lastResult && lastResult.commit) || m.commit || '').slice(0, 7);
  const tone = busy ? 'processing' : m.merged || showMergeResult ? 'merged' : m.tone || 'ready';

  return html`<section class=${cx('dlv-card', 'cmp-strip', 'is-in-stream', 'is-' + tone, open && 'is-open')} data-changes-card=${m.taskId || ''}>
    <div class="dlv-head cmp-strip-head">
      <span class=${cx('dlv-glyph', 'is-' + tone)} aria-hidden="true">
        ${busy ? html`<${Icon} name="dots" />` : tone === 'attention' ? '!' : '✓'}
      </span>
      <div class="dlv-main">
        <div class="dlv-title-row">
          <span class="dlv-title cmp-strip-t">${m.headline || m.text || 'All steps finished'}</span>
          ${m.review ? html`<span class=${cx('msg-chip', m.review.cls)} title=${m.review.tip || null}>${m.review.label}</span>` : null}
          ${canExpand ? html`<button type="button" class="dlv-stat-btn cmp-strip-toggle" aria-expanded=${open} onClick=${() => setOpen((v) => !v)} title=${open ? 'Hide changed files' : 'Show changed files'}>
            <span class="cmp-strip-chev" aria-hidden="true">${open ? '▾' : '▸'}</span>
            <span>${m.filesCount || (files.length + (files.length === 1 ? ' file' : ' files'))}</span>
            <span class="cmp-strip-stat"><span class="dv-a">+${m.added || 0}</span> <span class="dv-d">−${m.deleted || 0}</span></span>
          </button>` : null}
        </div>
        ${m.subtitle ? html`<div class="dlv-sub">${m.subtitle}</div>` : null}
      </div>
      <div class="dlv-actions">
        ${m.canReview ? html`<button type="button" data-act="review" disabled=${busy} class="cmp-btn" onClick=${() => onArm('review')}>Review</button>` : null}
        ${m.canCommit ? html`<button type="button" data-act="commit" disabled=${busy}
          class=${cx('cmp-btn', m.primaryAct === 'commit' && 'is-primary', armed === 'commit' && 'is-active')} onClick=${() => onArm('commit')}>Commit</button>` : null}
        ${m.canMerge ? html`<button type="button" data-act="merge" disabled=${busy}
          class=${cx('cmp-btn', m.primaryAct === 'merge' && 'is-primary', armed === 'merge' && 'is-active')} onClick=${() => onArm('merge')}>Merge</button>` : null}
        ${m.onClose && !m.closePending ? html`<button type="button" data-act="close" disabled=${busy}
          class=${cx('cmp-btn', m.primaryAct === 'close' ? 'is-primary' : 'is-ghost')} onClick=${() => onArm('close')}>Close</button>` : null}
      </div>
    </div>

    ${busy ? html`<div class="dlv-status is-processing" data-dlv-processing=${busyAct} role="status">
      <${Icon} name="dots" />
      <span>${processingText}</span>
    </div>` : null}

    ${!busy && m.closePending ? html`<div class="dlv-status is-processing" data-dlv-closing role="status">
      <${Icon} name="dots" />
      <span>Planner is writing the closing summary…</span>
      <span class="cmp-gap"></span>
      ${m.onCloseDirect ? html`<button type="button" data-act="close-direct" class="cmp-btn is-ghost"
        onClick=${() => runAction('close-direct', '')}>Close without summary</button>` : null}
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

    ${showMergeResult ? html`<div class="dlv-status is-result" data-dlv-result="merge">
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

    ${open && canExpand ? html`<div class="cmp-strip-files">${files.map((f) => {
      const { name, dir } = splitPath(f.path);
      const st = STATUS_MARK[f.status] || 'M';
      return html`<button type="button" key=${f.path} class="cmp-strip-file" title=${f.path} onClick=${() => m.onOpenFile && m.onOpenFile(f.path)}>
        <span class=${cx('cmp-strip-st', 'is-' + (f.status || 'modified'))}>${st}</span>
        <span class="cmp-strip-name">${name}</span>
        ${dir ? html`<span class="cmp-strip-dir">${dir}</span>` : null}
        <span class="cmp-gap"></span>
        <span class="cmp-strip-stat">${f.added ? html`<span class="dv-a">+${f.added}</span>` : null}${f.deleted ? html` <span class="dv-d">−${f.deleted}</span>` : null}</span>
      </button>`;
    })}</div>` : null}
  </section>`;
}

// "Needs you": the items waiting on a person, each a link to its thread. model: lib/thread.js needsYouModel
function NeedsBlock({ model, ctx }) {
  return html`<div class="needs-wrap"><${NeedsYou} needs=${model} onOpen=${ctx.openItem} /></div>`;
}

const KINDS = { sep: DaySep, msg: Message, evt: EventRow, story: StoryBlock, card: AgentCard,
  needs: NeedsBlock, changes: ChangesCard };

export function Stream({ blocks, taskId, emptyHtml, ctx }) {
  if (!blocks.length) return html`<${Block} key="empty" html=${emptyHtml} />`;
  return h('div', { class: 'stream', key: taskId }, blocks.map((b) => {
    const C = KINDS[b.kind];
    return C ? h(C, { key: b.key, model: b.model, ctx }) : h(Block, { key: b.key, html: b.html });
  }));
}
