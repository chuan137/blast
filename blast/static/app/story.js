// The plan thread's blocks: one per work item (and per earlier attempt), plus the card for
// a run that belongs to no item. The page script builds each model; these draw it, keep the
// open/closed choices and the reply being typed in the store, and call back for anything
// that reaches the server.
import { useEffect } from 'preact/hooks';
import { html } from './html.js';
import { expand, drafts, diffs } from './store.js';
import { Icon } from './icons.js';
import { SpeakerName } from './blocks.js';
import { FileLinks } from './file-link.js';
import { Block } from './html-bridge.js';
import { useTick } from './hooks.js';
import { relTime } from './lib/index.js';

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

// What a blocked item offers on its amber card. Replying and dropping take words, so they open the item's
// thread with the composer focused; Retry takes none and acts here. An item that waits for a person has no
// buttons here: its thread link is the way in (lib/models.js renderStoryBlock).
function Actions({ actions: a, ctx }) {
  const has = (act) => a.buttons.some((b) => b.act === act);
  const open = () => ctx.openItem(a.key, { focus: true });
  const act = (name) => ctx.submitItemAction(a.taskId, a.key, name);
  return html`<div class="sb-actions" data-act-for=${a.key}>
    ${has('approve') ? html`<button type="button" class="sb-btn is-primary" data-act="approve" onClick=${() => act('approve')}>Approve</button>` : null}
    ${has('reply') ? html`<button type="button" class=${cx('sb-btn', !has('approve') && 'is-primary')} data-act="reply" onClick=${open}>
      <${Icon} name="reply" />${a.human && a.waitsFor === 'answer' ? 'Answer' : 'Reply'}</button>` : null}
    ${has('resolve') ? html`<button type="button" class="sb-btn" data-act="resolve" title=${a.buttons.find((b) => b.act === 'resolve').title}
      onClick=${a.human ? () => act('resolve') : open}>${a.buttons.find((b) => b.act === 'resolve').label}</button>` : null}
    ${has('reject') ? html`<button type="button" class="sb-btn" data-act="reject" onClick=${open}>Reject…</button>` : null}
    ${a.session ? html`<button type="button" class="sb-btn is-ghost" data-act="session" title=${'Copy: ' + a.session} onClick=${() => ctx.copyText(a.session)}>Copy session</button>` : null}
    ${has('retry') ? html`<button type="button" class="sb-btn" data-act="retry" onClick=${() => act('retry')}>Retry</button>` : null}
    ${has('drop') ? html`<button type="button" class="sb-btn is-ghost" data-act="drop" onClick=${open}>Drop…</button>` : null}
  </div>`;
}

// Under an item whose thread has a conversation: "3 replies · you, implementer · last reply 12 min ago".
// thread: lib/models.js threadLink
function ThreadLine({ thread: t, ctx }) {
  useTick(60000);
  return html`<div class="sb-thread">
    ${t.label || t.reply ? html`<button type="button" class="sb-thread-link" title=${t.label ? "Open this item's thread" : 'Open the thread and reply'}
      onClick=${() => ctx.openItem(t.key, t.reply ? { focus: !t.label } : undefined)}>
      <${Icon} name="reply" />${t.label || 'Reply'}</button>` : null}
    ${t.label && (t.people || []).length ? html`<span class="sb-thread-ppl">${t.people.map((p) => html`<b key=${p.name} class=${p.person ? 'is-person' : null}
      style=${'--hue: ' + p.hue}>${p.name}</b>`)}</span>` : null}
    ${t.label && t.lastTs ? html`<span class="sb-thread-last">last reply ${relTime(t.lastTs)}</span>` : null}
    ${t.note ? html`<span class="sb-thread-note">${t.note}</span>` : null}
  </div>${t.label && t.last ? html`<div class="q-last" title=${t.last.text}><b>${t.last.who}</b> ${t.last.text}</div>` : null}`;
}

// The hover bar of an item: reply in its thread, copy its session's resume command. acts: { reply, session }
function HoverActions({ m, ctx }) {
  if (!m.acts || (!m.acts.reply && !m.acts.session)) return null;
  return html`<div class="sb-hover" role="toolbar" aria-label="Item actions">
    ${m.acts.reply ? html`<button type="button" onClick=${() => ctx.openItem(m.thread ? m.thread.key : m.key, { focus: true })}
      title="Open the thread and reply"><${Icon} name="reply" />Reply in thread</button>` : null}
    ${m.acts.session ? html`<button type="button" onClick=${() => ctx.copyText(m.acts.session)} title=${'Copy: ' + m.acts.session}>Copy session</button>` : null}
  </div>`;
}

export function StoryBlock({ model: m, ctx }) {
  const cls = cx(m.isNew && 'is-new', 'sb', 'sb-' + m.st, m.ready && 'sb-ready', m.result && 'sb-result', m.logic && 'sb-logic',
    m.acts && 'has-hover');
  return html`<article class=${cls} style=${'--sb-hue: ' + m.hue} data-eid=${m.eid} title=${m.tip}>
    ${anchors(m.anchors)}
    <${HoverActions} m=${m} ctx=${ctx} />
    <header class="sb-head">
      <i class="sb-mark" title=${m.stateTip}>${m.mark || null}</i>
      ${m.ask ? html`<span class="sb-who sb-asker" style=${'--sb-hue: ' + m.ask.hue}>${m.ask.name ? m.ask.name + ' ' : ''}${m.ask.verb}</span>` : null}
      <b class="sb-title">${m.title}</b>
      ${m.role ? html`<span class="sb-who">${m.role}${m.model ? html`<span class="sb-model"> · ${m.model}</span>` : null}</span>` : null}
      ${m.tag ? html`<span class="sb-tag">${m.tag}</span>` : null}
      ${m.bad ? html`<span class="ac-bad">${m.bad}</span>` : null}
      ${m.meta ? html`<span class="sb-meta">${m.meta}</span>` : null}
    </header>
    ${m.bodyHtml ? html`<div class="sb-out" dangerouslySetInnerHTML=${raw(m.bodyHtml)}></div>` : null}
    ${m.answer ? html`<div class="sb-answer"><${SpeakerName} speaker=${m.answer.speaker} /><div class="sb-out" dangerouslySetInnerHTML=${raw(m.answer.bodyHtml)}></div></div>` : null}
    ${m.spec ? html`<${Spec} spec=${m.spec} />` : null}
    ${m.changes ? html`<${Changes} changes=${m.changes} ctx=${ctx} />` : null}
    <${FileLinks} files=${m.files} cls="sb-files" ctx=${ctx} />
    ${m.actions ? html`<${Actions} actions=${m.actions} ctx=${ctx} />` : null}
    ${m.thread ? html`<${ThreadLine} thread=${m.thread} ctx=${ctx} />` : null}
  </article>`;
}

// A question for the person: the agent's message "@you …", its marker on the rail (open ?, resolved ✓), and
// the line that opens its thread to talk it over. model: lib/models.js questionModel
export function QuestionBlock({ model: m, ctx }) {
  useTick(60000);
  const go = () => ctx.openItem(m.key, { focus: m.open });
  const t = m.thread;
  return html`<article class=${cx('msg', 'q-msg', 'is-' + m.st)} data-eid=${m.eid}>
    <div class="msg-gutter"><i class="q-mark" title=${m.open ? 'Waits for your answer' : m.state}>${m.mark}</i></div>
    <div class="msg-main">
      ${anchors(m.anchors)}
      <header class="msg-head">
        <${SpeakerName} speaker=${m.speaker} /><span class="msg-kind">question</span>
        ${m.time ? html`<span class="msg-time" title=${m.timeTitle}>${m.time}</span>` : null}
        ${m.state ? html`<span class="q-state">${m.state}</span>` : null}
      </header>
      <div class="msg-text q-text"><span class="mention">@you</span> ${m.title}</div>
      <div class="sb-thread">
        <button type="button" class="sb-thread-link" title=${m.open ? 'Open the thread and answer' : 'Open the thread'} onClick=${go}>
          <${Icon} name="reply" />${t && t.label ? t.label : m.open ? 'Reply' : 'Open thread'}</button>
        ${t && t.label && (t.people || []).length ? html`<span class="sb-thread-ppl">${t.people.map((p) => html`<b key=${p.name}
          class=${p.person ? 'is-person' : null} style=${'--hue: ' + p.hue}>${p.name}</b>`)}</span>` : null}
        ${t && t.label && t.lastTs ? html`<span class="sb-thread-last">last comment ${relTime(t.lastTs)}</span>` : null}
      </div>
      ${t && t.last ? html`<div class="q-last" title=${t.last.text}><b>${t.last.who}</b> ${t.last.text}</div>` : null}
      ${m.answer ? html`<div class="st-answer"><${SpeakerName} speaker=${m.answer.speaker} />
        <div class="st-answer-text" dangerouslySetInnerHTML=${raw(m.answer.html)}></div></div>` : null}
    </div>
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
