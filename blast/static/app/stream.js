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
import { BuddyTurn, BuddyPending, liveRows } from './buddy-workspace.js';
import { expand, drafts } from './store.js';
import { useTick } from './hooks.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');
const STATUS_MARK = { added: 'A', deleted: 'D', renamed: 'R', modified: 'M' };
function splitPath(p) {
  const s = String(p || ''), i = s.lastIndexOf('/');
  return i < 0 ? { name: s, dir: '' } : { name: s.slice(i + 1), dir: s.slice(0, i) };
}

// Delivery card at the end of the main timeline when all active steps are done and the task waits on the person:
// 1. Attention needed (Review / Commit / Merge) -> 2. Processing (live status) -> 3. Result (committed / merged).
export function ChangesCard({ model: m }) {
  const [open, setOpen] = useState(false);
  const [armed, setArmed] = useState(null);   // 'commit' | 'merge' | null
  const [msg, setMsg] = useState(m.defaultMessage || '');
  const [drafting, setDrafting] = useState(false);
  const [draftNote, setDraftNote] = useState('');
  const edited = useRef(false);   // the person typed: a late draft must not overwrite it
  const draftSeq = useRef(0);     // only the newest request may answer
  const [busyAct, setBusyAct] = useState(''); // '' | 'commit' | 'merge'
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
    if (act === 'review') { m.onReview && m.onReview(); return; }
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

// The one line of a running conversation: what its agents are at now (liveRows, ticking)
function Activity({ model: m }) {
  useTick(1000);
  const rows = liveRows(m.task, Date.now() / 1000).filter((r) => m.runKeys.includes(r.key));
  if (!rows.length) return html`<div class="msg-wait conv-now"><${Icon} name="dots" /> <span class="msg-muted">working…</span></div>`;
  const r = rows[rows.length - 1];
  const secs = r.secs === null ? '' : r.secs >= 60 ? Math.floor(r.secs / 60) + 'm' : r.secs + 's';
  return html`<div class="msg-wait conv-now"><${Icon} name="dots" /> <span><b>${r.role}</b>${r.title ? ' · ' + r.title : ''}${secs ? ' · ' + secs : ''}${rows.length > 1 ? ' · +' + (rows.length - 1) : ''}${r.note ? html`<span class="msg-muted"> — ${r.note}</span>` : null}</span></div>`;
}

// A reply to the conversation (POST /api/tasks/message with reply_to)
function ConvReply({ model: m, ctx }) {
  const key = m.eid;
  const [text, setText] = useState(drafts.peek(key) || '');
  const send = async (e) => {
    e.preventDefault();
    if (text.trim() && await ctx.replyConv(m.task.id, m.id, text)) { drafts.delete(key); setText(''); }
  };
  return html`<form class="bd-add conv-reply" onSubmit=${send}>
    <input class="qc-in" type="text" name="reply" value=${text} placeholder="Reply…"
      onInput=${(e) => { drafts.set(key, e.target.value); setText(e.target.value); }} />
    <button type="submit" class="cmp-btn" disabled=${!text.trim()}>Reply</button></form>`;
}

// What a person said and what it set off (lib/conv.js renderConv): their words, then one line for how it
// stands; the blocks it holds show when opened.
export function Conv({ model: m, ctx }) {
  const open = expand.get(m.eid) === true;
  const status = m.st === 'running' ? html`<${Activity} model=${m} />`
    : m.st === 'waiting' ? html`<div class="msg-wait conv-now"><span class="msg-muted">waiting for its turn</span></div>`
    : m.need ? html`<button type="button" class="msg-ask-ref is-open conv-need" onClick=${() => ctx.openItem(m.need.key)}>
        <i aria-hidden="true">!</i><span class="msg-ask-q">${m.need.title}</span><span class="msg-ask-go">${m.st === 'you' ? 'Answer' : 'Blocked'} ›</span></button>`
    : m.st === 'blocked' ? html`<div class="msg-wait conv-now">blocked</div>`
    : m.resultHtml ? html`<div class="msg-text is-full conv-result">✓ <span dangerouslySetInnerHTML=${{ __html: m.resultHtml }}></span></div>` : null;
  const model = {
    speaker: m.speaker, eid: m.eid, anchors: open ? [] : m.anchors, time: m.time, timeTitle: m.timeTitle,
    cls: cx('conv', 'st-' + m.st, open && 'conv-open'),
    attrs: { 'data-conv-state': m.st, 'data-conv-items': m.items.join(' ') },
    body: html`${m.handledWith ? html`<div class="msg-muted conv-with">handled together with “${m.handledWith}”</div>` : null}${m.words.map((w) => html`<div key=${w.id} class="msg-text is-full conv-word" id=${open ? 'entry-' + w.id : null} dangerouslySetInnerHTML=${{ __html: w.html }}></div>`)}${status}`,
    children: html`${m.members.length || m.canReply ? html`<button type="button" class="msg-replies conv-toggle" aria-expanded=${String(open)}
        onClick=${(e) => { e.stopPropagation(); expand.set(m.eid, !open); }}>${open ? 'Hide thread' : m.members.length ? 'Show thread' : 'Reply'}</button>` : null}
      ${open ? html`<div class="msg-embedded">${m.members.map((b) => h(KINDS[b.kind] || Block, KINDS[b.kind] ? { key: b.key, model: b.model, ctx } : { key: b.key, html: b.html }))}
        ${m.canReply ? html`<${ConvReply} model=${m} ctx=${ctx} />` : null}</div>` : null}`,
  };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

const KINDS = { conv: Conv, sep: DaySep, msg: Message, evt: EventRow, story: StoryBlock, card: AgentCard,
  needs: NeedsBlock, changes: ChangesCard,
  buddy: BuddyTurn, 'buddy-pending': BuddyPending };

export function Stream({ blocks, taskId, emptyHtml, ctx }) {
  if (!blocks.length) return html`<${Block} key="empty" html=${emptyHtml} />`;
  return h('div', { class: 'stream', key: taskId }, blocks.map((b) => {
    const C = KINDS[b.kind];
    return C ? h(C, { key: b.key, model: b.model, ctx }) : h(Block, { key: b.key, html: b.html });
  }));
}
