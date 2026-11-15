// The plan thread's blocks: one per work item (and per earlier attempt), plus the card for
// a run that belongs to no item. The page script builds each model; these draw it, keep the
// open/closed choices and the reply being typed in the store, and call back for anything
// that reaches the server.
import { useEffect } from 'preact/hooks';
import { html } from './html.js';
import { expand, drafts, diffs, replying } from './store.js';
import { Icon } from './icons.js';
import { FileLinks } from './file-link.js';
import { Block } from './html-bridge.js';
import { Composer } from './composer.js';
import { fmtClock, plural } from './lib/index.js';

const raw = (markup) => ({ __html: markup });
const cx = (...parts) => parts.filter(Boolean).join(' ');
const anchors = (ids) => ids.map((id, i) => html`<a key=${i} class="ac-anchor" id=${'entry-' + id}></a>`);

// "Target" / "Success criteria" folded under the item's headline
function Spec({ spec }) {
  const open = expand.get(spec.key) === true;
  return html`<details class="sb-spec" open=${open} onToggle=${(e) => expand.set(spec.key, e.currentTarget.open)}>
    <summary><span class="sb-spec-preview">${spec.preview}</span></summary>
    <div class="sb-spec-body">
      ${spec.targetHtml ? html`<div><div class="sb-spec-label">Target</div><${Block} html=${spec.targetHtml} /></div>` : null}
      ${spec.successHtml ? html`<div><div class="sb-spec-label">Success criteria</div><${Block} html=${spec.successHtml} /></div>` : null}
    </div></details>`;
}

function Diff({ text }) {
  const lines = String(text || '').replace(/\n$/, '').split('\n');
  return html`<div class="ch-diff">${lines.map((l, i) => {
    const c = /^(diff --git|index |--- |\+\+\+ |new file|deleted file|similarity|rename )/.test(l) ? 'd-file'
      : l.indexOf('@@') === 0 ? 'd-hunk' : l[0] === '+' ? 'd-add' : l[0] === '-' ? 'd-del' : '';
    return html`<div key=${i} class=${c || null}>${l || ' '}</div>`;
  })}</div>`;
}

// Files and the diff of an item's latest run; the diff is fetched when the block is first opened
function Changes({ changes: c, ctx }) {
  const open = expand.get(c.key) === true;
  const d = c.diffRef ? diffs.get(c.diffRef) : undefined;
  useEffect(() => {
    if (open && c.diffRef && diffs.peek(c.diffRef) === undefined) ctx.fetchDiff(c.diffRef);
  });
  let diff = null;
  if (open && c.diffRef) {
    if (d && d.content != null) diff = html`<${Diff} text=${d.content} />`;
    else if (d && d.error) diff = html`<div class="ch-file">${d.error}</div>`;
    else diff = html`<div class="ch-file">Loading diff…</div>`;
  }
  return html`<details class="sb-changes" open=${open} onToggle=${(e) => expand.set(c.key, e.currentTarget.open)}>
    <summary>${c.fileCount} · <span class="ch-add">+${c.added}</span> <span class="ch-del">−${c.deleted}</span> · ${c.commitCount}</summary>
    ${open ? html`<div class="ch-files">${c.files.map((f) => html`<div class="ch-file" key=${f.path}><span>${f.path}</span><span class="ch-add">+${f.added}</span><span class="ch-del">−${f.deleted}</span></div>`)}</div>` : null}
    ${diff}</details>`;
}

// An answer box, or Approve / Reject, or Retry / Drop. What is typed survives a refresh.
function Actions({ actions: a, ctx }) {
  const value = drafts.get(a.id);
  const onInput = (e) => drafts.set(a.id, e.currentTarget.value);
  const field = a.input
    ? html`<input class="sb-act-text" type="text" placeholder=${a.hint} value=${value} onInput=${onInput} />`
    : html`<textarea class="sb-act-text" rows="2" placeholder=${a.hint} value=${value} onInput=${onInput}></textarea>`;
  return html`<div class="sb-actions" data-act-for=${a.key}>${field}
    <div class="sb-act-btns">${a.buttons.map((b, i) => html`<button type="button" key=${b.act}
      class=${cx('sb-act-btn', i === 0 && 'is-primary')} data-act=${b.act}
      onClick=${() => ctx.submitItemAction(a.taskId, a.key, b.act)}>${b.label}</button>`)}</div></div>`;
}

// "↩ Reply" on the main timeline: a one-line composer under the item and its last messages, indented.
// The composer is the thread view's, in compact form, on the same draft; one is open at a time.
// reply: { taskId, key, draftKey } (lib/thread.js inlineReplyLink); the data comes from ctx.inlineReply(taskId, key).
function InlineReply({ reply: r, ctx }) {
  const open = replying.value === r.draftKey;
  const shown = expand.get('inline:' + r.draftKey) === true;
  const d = open || shown ? ctx.inlineReply(r.taskId, r.key) : null;
  if (!d) return null;
  const hide = () => { if (open) replying.value = null; expand.set('inline:' + r.draftKey, false); };
  return html`<div class="sb-inline" data-inline-for=${r.key}>
    ${d.earlier ? html`<div class="sb-im-more">${plural(d.earlier, 'earlier message')} in the thread</div>` : null}
    ${d.messages.map((m) => html`<div key=${m.id} class=${cx('sb-im', 'is-' + m.kind)}>
      <b class="sb-im-who">${m.who}</b>
      <span class="sb-im-meta">${m.kind === 'turn' ? 'turn · ' + m.word + ' · ' : m.word ? m.word + ' · ' : ''}${fmtClock(m.ts)}</span>
      ${m.note ? html`<span class="sb-im-note">${m.note}</span>` : null}
      ${m.text ? html`<div class="sb-im-text">${m.text}</div>` : null}</div>`)}
    ${open ? html`<${Composer} draftKey=${r.draftKey} compact=${true} autoFocus=${true} placeholder=${d.placeholder}
      buttons=${[{ act: 'reply', label: 'Reply', kind: 'primary', title: d.title }]}
      candidates=${(trigger, query) => ctx.candidates(r.taskId, trigger, query)}
      onEscape=${() => { replying.value = null; }}
      onAction=${(act, text) => {
        const out = ctx.sendReply(r.taskId, r.key, text);
        if (out && typeof out.then === 'function') out.then((ok) => { if (ok && replying.peek() === r.draftKey) replying.value = null; });
        return out;
      }} />` : null}
    ${shown && !open ? html`<button type="button" class="sb-im-hide" onClick=${hide}>Hide</button>` : null}
  </div>`;
}

export function StoryBlock({ model: m, ctx }) {
  const cls = cx(m.isNew && 'is-new', 'sb', 'sb-' + m.st, m.ready && 'sb-ready', m.result && 'sb-result', m.logic && 'sb-logic');
  return html`<article class=${cls} style=${'--sb-hue: ' + m.hue} data-eid=${m.eid} title=${m.tip}>
    ${anchors(m.anchors)}
    <header class="sb-head">
      <i class="sb-mark" title=${m.stateTip}>${m.running ? html`<${Icon} name="dots" />` : m.mark}</i>
      <b class="sb-title">${m.title}</b>
      <span class="sb-who">${m.role}${m.model ? html`<span class="sb-model"> · ${m.model}</span>` : null}</span>
      ${m.tag ? html`<span class="sb-tag">${m.tag}</span>` : null}
      ${m.bad ? html`<span class="ac-bad">${m.bad}</span>` : null}
      ${m.meta ? html`<span class="sb-meta">${m.meta}</span>` : null}
    </header>
    ${m.bodyHtml ? html`<div class="sb-out" dangerouslySetInnerHTML=${raw(m.bodyHtml)}></div>` : null}
    ${m.spec ? html`<${Spec} spec=${m.spec} />` : null}
    ${m.changes ? html`<${Changes} changes=${m.changes} ctx=${ctx} />` : null}
    ${m.actions ? html`<${Actions} actions=${m.actions} ctx=${ctx} />` : null}
    <${FileLinks} files=${m.files} cls="sb-files" ctx=${ctx} />
    ${m.thread ? html`<div class="sb-thread">
      <button type="button" class="sb-thread-link" title="Open this item's thread" onClick=${() => ctx.openItem(m.thread.key)}>${m.thread.label}</button>
      ${m.thread.note ? html`<span class="sb-thread-note">${m.thread.note}</span>` : null}
      ${m.reply ? html`<button type="button" class="sb-reply-link" title="Reply without leaving the timeline"
        onClick=${() => {
          if (replying.peek() === m.reply.draftKey) { replying.value = null; return; }
          expand.set('inline:' + m.reply.draftKey, true);
          replying.value = m.reply.draftKey;
        }}>↩ Reply</button>` : null}</div>
    ${m.reply ? html`<${InlineReply} reply=${m.reply} ctx=${ctx} />` : null}` : null}
  </article>`;
}

// An earlier attempt at an item: one line that opens to what it said
export function PriorBlock({ model: m, ctx }) {
  const open = expand.get(m.key) === true;
  return html`<article class=${cx(m.isNew && 'is-new', 'sb', 'sb-prior', open && 'is-open')} style=${'--sb-hue: ' + m.hue} data-eid=${m.eid}>
    ${anchors(m.anchors)}
    <header class="sb-head" onClick=${() => expand.set(m.key, !open)} title=${'Click to ' + (open ? 'collapse' : 'expand') + ' attempt ' + m.attempt}>
      <i class="sb-mark">${m.mark}</i>
      <b class="sb-title">${m.title}</b>
      <span class="sb-who">${m.role}${m.model ? html`<span class="sb-model"> · ${m.model}</span>` : null}</span>
      <span class="sb-tag">${m.tag}</span>
      ${m.head ? html`<span class="sb-prior-preview">${m.head}</span>` : null}
      <span class="sb-meta">${m.meta}<span class="sb-prior-chev">▸</span></span>
    </header>
    <div class="sb-out">
      ${m.bodyHtml ? html`<${Block} html=${m.bodyHtml} />` : null}
      <${FileLinks} files=${m.files} cls="sb-files" ctx=${ctx} />
      ${m.retryHtml ? html`<div class="sb-prior-retry"><div class="sb-spec-label">Retry prompt</div><${Block} html=${m.retryHtml} /></div>` : null}
    </div>
  </article>`;
}

// A run that belongs to no item
export function AgentCard({ model: m, ctx }) {
  return html`<article class=${cx(m.isNew && 'is-new', 'ac', m.working && 'is-working')} style=${'--ac-hue: ' + m.hue} data-eid=${m.eid} title=${m.tip}>
    ${anchors(m.anchors)}
    <header class="ac-head"><b class="ac-role">${m.role}</b>
      ${m.model ? html`<span class="ac-model">${m.model}</span>` : null}
      ${m.working ? html`<${Icon} name="dots" /><span class="ac-model">working</span>` : null}
      ${m.bad ? html`<span class="ac-bad">${m.bad}</span>` : null}
      <span class="ac-meta">${m.meta}</span></header>
    ${m.outHtml ? html`<div class="ac-out msg-text" dangerouslySetInnerHTML=${raw(m.outHtml)}></div>` : null}
    <${FileLinks} files=${m.files} cls="ac-files" ctx=${ctx} />
  </article>`;
}
