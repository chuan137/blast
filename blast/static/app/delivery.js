import { useRef, useState } from 'preact/hooks';
import { html } from './html.js';
import { Icon } from './icons.js';
import { DiffPill } from './story.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');

export function DeliveryCard({ model: m, ctx }) {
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
        ${m.canReview ? html`<${DiffPill} diff=${{ item: '', files: m.files.length, added: m.added, deleted: m.deleted }}
          title="Open the task diff in the Changes tab" onOpen=${ctx.openDiff} />` : null}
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
