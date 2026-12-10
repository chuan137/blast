// The plan thread's blocks: one per work item (earlier attempts live in its thread), plus the card for
// a run that belongs to no item. The page script builds each model; these draw it, keep the
// open/closed choices and the reply being typed in the store, and call back for anything
// that reaches the server.
import { html } from './html.js';
import { expand } from './store.js';
import { Icon } from './icons.js';
import { Message, SpeakerName, runTools } from './blocks.js';
import { fmtClock } from './lib/index.js';
import { FileLinks, RefChip } from './file-link.js';
import { HumanCard } from './question-card.js';
import { BodyFields, CompactFields, hasAttachFields, statusChips } from './field-value.js';

const raw = (markup) => ({ __html: markup });
const cx = (...parts) => parts.filter(Boolean).join(' ');
const anchors = (ids) => ids.map((id, i) => html`<a key=${i} class="ac-anchor" id=${'entry-' + id}></a>`);

// What a blocked item offers on its amber card. Replying and dropping take words, so they open the item's
// thread with the composer focused; Retry takes none and acts here. An item that waits for a person has no
// buttons here: its thread link is the way in (lib/models.js renderStoryBlock).
function Actions({ actions: a, ctx }) {
  const has = (act) => a.buttons.some((b) => b.act === act);
  const open = () => ctx.openItem(a.key, { focus: true });
  const act = (name) => ctx.submitItemAction(a.taskId, a.key, name);
  return html`<div class="msg-actions" data-act-for=${a.key}>
    ${has('approve') ? html`<button type="button" class="msg-btn is-primary" data-act="approve" onClick=${() => act('approve')}>Approve</button>` : null}
    ${has('reply') ? html`<button type="button" class=${cx('msg-btn', !has('approve') && 'is-primary')} data-act="reply" onClick=${open}>
      <${Icon} name="reply" />${a.human && a.waitsFor === 'answer' ? 'Answer' : 'Reply'}</button>` : null}
    ${has('resolve') ? html`<button type="button" class="msg-btn" data-act="resolve" title=${a.buttons.find((b) => b.act === 'resolve').title}
      onClick=${a.human ? () => act('resolve') : open}>${a.buttons.find((b) => b.act === 'resolve').label}</button>` : null}
    ${has('reject') ? html`<button type="button" class="msg-btn" data-act="reject" onClick=${open}>Reject…</button>` : null}
    ${a.session ? html`<button type="button" class="msg-btn is-ghost" data-act="session" title=${'Copy: ' + a.session} onClick=${() => ctx.copyText(a.session)}>Copy session</button>` : null}
    ${has('retry') ? html`<button type="button" class="msg-btn" data-act="retry" onClick=${() => act('retry')}>Retry</button>` : null}
    ${has('drop') ? html`<button type="button" class="msg-btn is-ghost" data-act="drop" onClick=${open}>Drop…</button>` : null}
  </div>`;
}

// The Result's one footer row: the compact diff stat, which opens the task diff (only with a diff), then file links inline.
// Nothing at all when there is neither (N=0, no documents).
function ResultFoot({ res: r, ctx }) {
  const c = r.changes;
  if (!c && !r.files.length) return null;
  const meta = c ? [c.files, c.branch].filter(Boolean) : [];
  return html`<div class="sr-foot">
    ${c ? html`<button type="button" class="sr-stat" title="Open the task diff in the Changes tab" onClick=${() => ctx.openDiff('')}>
      <span class="sr-seg">±</span>${meta.map((x) => html`<span key=${x} class="sr-seg">${x}</span>`)}<span class="sr-seg"><span class="dv-a">+${c.added}</span> <span class="dv-d">−${c.deleted}</span></span></button>` : null}
    ${r.files.length ? html`<${FileLinks} files=${r.files} cls="sr-files" ctx=${ctx} />` : null}
  </div>`;
}

// The Slack-style reply bar under an item's summary: participant mini-avatars, "N replies", last time, and live status.
function ReplyBar({ th, onOpen }) {
  if (!th || (!th.label && !th.note && !th.blocked)) return null;
  const people = th.people || [];
  const tip = 'Open the thread' + (th.lastTs ? ' · last reply ' + fmtClock(th.lastTs) : '');
  return html`<button type="button" class=${cx('msg-replies', th.blocked && 'is-blocked')} title=${tip} onClick=${(e) => { e.stopPropagation(); if (onOpen) onOpen(e); }}>
    ${people.length ? html`<span class="msg-reply-avatars" aria-hidden="true">${people.slice(0, 4).map((p, i) => html`
      <span key=${(p.name || '') + i} class=${cx('msg-reply-av', !p.person && p.name === th.busy && 'is-busy')} style=${'--hue: ' + (p.person ? 'var(--person)' : p.hue)} title=${p.name}>
        ${p.person ? (p.name === 'you' ? html`<${Icon} name="person" />` : String(p.name || '?').slice(0, 2).toUpperCase()) : String(p.name || '?').charAt(0).toUpperCase()}
      </span>`)}</span>` : null}
    ${th.blocked ? html`<span class="msg-reply-state">${th.blocked} is <em>blocked</em></span>` : null}
    ${th.label ? html`<span class="msg-reply-count">${th.label}</span>` : null}
    ${th.lastTs && th.label ? html`<span class="msg-reply-time">${fmtClock(th.lastTs)}</span>` : null}
    ${th.note ? html`<span class=${cx('msg-reply-note', th.label && th.busy && th.note === th.busy + ' working…' && 'is-live')}>${th.note}</span>` : null}
    <span class="msg-reply-chev" aria-hidden="true">›</span>
  </button>`;
}

// The open questions raised in this item's thread: one hint each, which jumps to the card in its direct parent's thread.
// Gone once the question is answered or dropped.
const ASK_MARK = { open: ['!', 'Waiting for your answer'], answered: ['✓', 'Answered'], closed: ['✕', 'Dropped'] };

function AskRefs({ asks, ctx }) {
  return html`<div class="msg-ask-refs">${asks.map((a) => {
    const [mark, label] = ASK_MARK[a.state];
    const tip = label + ': ' + a.title;
    return html`<button key=${a.key} type="button" class=${'msg-ask-ref is-' + a.state} data-ask=${a.key} title=${tip} aria-label=${tip}
      onClick=${() => ctx.openItem(a.parent, { child: a.key })}><i aria-hidden="true">${mark}</i>${a.state === 'open'
        ? html`<span class="msg-ask-q">${a.title}</span><span class="msg-ask-go">Answer ›</span>` : null}</button>`;
  })}</div>`;
}

// One work item of the main thread: the unified Message row (blocks.js) with the item's state as its badge
// and its main line (the conclusion, else the title), then the body, attachments and replies.
export function StoryBlock({ model: m, ctx }) {
  // an open question is a card of its own: no avatar, name or chips, just the question and its options
  if (m.card) {
    // already pinned on top (the same form twice would share its radio groups): one line that points there
    if (m.pinned) {
      return html`<div class="qc-solo bd-pinned-ref msg-muted" data-eid=${m.eid} data-pinned-ref=${m.card.item.key}>
        ↑ ${m.card.item.title || m.card.item.key} · in the to-dos on top</div>`;
    }
    return html`<div class="qc-solo" data-eid=${m.eid}>
      <${HumanCard} task=${m.card.task} item=${m.card.item} thread=${m.card.thread} ctx=${ctx} inThread=${false} hideGoal=${false} /></div>`;
  }
  const embedded = m.embedded || [];
  const asks = m.asks || [];
  const speaker = m.container ? m.container : m.ask ? { person: false, name: m.ask.name || 'agent', hue: m.ask.hue, title: m.model || m.ask.name || 'agent' }
    : m.speaker ? m.speaker : { person: false, name: m.role || 'result', hue: m.hue, title: m.model || m.role || 'result' };
  const chips = [];
  if (m.ask) chips.push({ label: m.ask.verb, cls: 'is-ask' });
  if (m.tag) chips.push({ label: m.tag, cls: 'is-tag' });
  if (m.bad) chips.push({ label: m.bad, cls: 'is-bad' });
  chips.push(...statusChips(m.fields));
  // on the main thread a running step with nothing said yet gets the same block as a thread with messages
  const solo = !!(ctx.selectItem && m.running && !m.runningText && !m.result && !(m.thread && (m.thread.label || m.thread.note)));
  const th = solo ? { key: m.key, label: '', lastTs: 0, busy: speaker.name, note: speaker.name + ' working',
    people: [{ name: speaker.name, hue: speaker.hue, person: false }] } : m.thread;
  if (m.res) m.res.chips.forEach((x) => chips.push({ label: x.label, code: x.sha, cls: cx('is-' + x.kind, x.cls), tip: x.tip }));
  // a running item says so once, in its `working` chip (models.js tag): no dots badge beside it; an open question already shows `asks you`
  const badge = m.mark && m.st !== 'done' && !m.running && !(m.ask && m.st === 'you') ? { label: m.mark, cls: 'is-' + m.st, title: m.stateTip } : null;
  const hasReplyBar = !!(th && (th.label || th.note || th.blocked));
  const inBar = !!(ctx.selectItem && !m.result && hasReplyBar);
  const diff = m.diff ? html`<button type="button" class=${cx('msg-diff', inBar && 'in-bar')} data-diff=${m.diff.item} title="Open this diff in the Changes tab"
    onClick=${() => ctx.openDiff(m.diff.item)}>± ${m.diff.files} · <span class="dv-a">+${m.diff.added}</span> <span class="dv-d">−${m.diff.deleted}</span></button>` : null;
  const attach = (hasAttachFields(m.fields) || (m.files && m.files.length) || (diff && !inBar) || m.res) ? html`<div class="msg-attach">
    <${CompactFields} rows=${m.fields} ctx=${ctx} /><${FileLinks} files=${m.files} cls="msg-files" ctx=${ctx} />${inBar ? null : diff}${m.res ? html`<${ResultFoot} res=${m.res} ctx=${ctx} />` : null}</div>` : null;
  const hasQa = !!(m.qaAnswers && m.qaAnswers.length) || !!m.declined || !!m.dropped;
  const usePreview = !m.result && !m.card && (m.bodyHtml || hasQa || m.processing || m.running || (m.bodyFields && m.bodyFields.length));
  const body = m.result ? html`${m.answer ? html`<div class="msg-answer"><${SpeakerName} speaker=${m.answer.speaker} /><div class="msg-text is-full" dangerouslySetInnerHTML=${raw(m.answer.bodyHtml)}></div></div>` : null}<${BodyFields} rows=${m.bodyFields} ctx=${ctx} />`
    : m.card ? html`<div class="msg-text is-full msg-card"><${HumanCard} task=${m.card.task} item=${m.card.item} thread=${m.card.thread} ctx=${ctx} inThread=${false} hideGoal=${true} /></div>`
    : usePreview ? html`<div class="msg-thread-preview">
      ${m.dropped ? html`<div class="msg-text is-full msg-qa-list"><span class="msg-qa-chip is-declined" data-dropped="1"><i class="msg-qa-no" aria-hidden="true">✕</i><b class="msg-qa-v">Dropped</b>${m.dropped.reason ? html`<span class="msg-qa-k">: ${m.dropped.reason}</span>` : null}</span></div>`
        : m.declined ? html`<div class="msg-text is-full msg-qa-list"><span class="msg-qa-chip is-declined" data-declined="1"><i class="msg-qa-no" aria-hidden="true">✕</i><b class="msg-qa-v">Declined</b></span></div>`
        : hasQa ? html`<div class="msg-text is-full msg-qa-list">${m.qaAnswers.map((a) => html`<span key=${a.name} class="msg-qa-chip" data-qa=${a.name}><i class="msg-qa-ok" aria-hidden="true">✓</i><span class="msg-qa-k">${a.name}:</span> ${a.file ? html`<b class="msg-qa-v">${String(a.file.preview || '').split('\n')[0]}</b> <${RefChip} r=${{ type: 'file', value: a.file.value }} ctx=${ctx} />` : html`<b class="msg-qa-v">${a.value}</b>`}</span>`)}</div>` : null}
      ${m.bodyHtml ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(m.bodyHtml)}></div>` : null}
      <${BodyFields} rows=${m.bodyFields} ctx=${ctx} />
      ${m.processing ? html`<div class="msg-wait is-processing" data-processing="1"><${Icon} name="dots" /> <span>${m.processing}</span></div>` : null}
      ${m.running && !solo && !(inBar && th.busy) ? html`<div class="msg-wait"><${Icon} name="dots" /> <span class="msg-muted">${m.runningText || 'working…'}</span></div>` : null}
    </div>`
    : html`${m.answer ? html`<div class="msg-answer"><${SpeakerName} speaker=${m.answer.speaker} /><div class="msg-text is-full" dangerouslySetInnerHTML=${raw(m.answer.bodyHtml)}></div></div>` : null}`;
  const openThread = () => (th && !solo && (th.label || th.reply) ? ctx.openItem(th.key, th.reply ? { focus: !th.label } : undefined) : ctx.openItem(m.key));
  const extra = [];
  // the main thread picks a card on click; its messages open from this tool (or the replies row, a double click, Enter)
  if (ctx.selectItem) extra.push({ icon: 'messages', title: 'Open the messages (Enter)', act: 'open', onClick: openThread });
  if (m.acts && m.acts.reply) extra.push({ icon: 'reply', label: 'Reply in thread', act: 'reply', onClick: () => ctx.openItem(m.thread ? m.thread.key : m.key, { focus: true }) });
  const tools = runTools({ quoteKey: m.mentionKey, askKey: m.mentionKey, promptRef: m.acts && m.acts.prompt, sessionCmd: m.acts && m.acts.session, extra }, ctx);
  const model = {
    speaker, statKey: m.key, eid: m.eid, anchors: m.anchors, isNew: m.isNew, time: m.meta, timeTitle: m.metaTip, stats: m.stats,
    cls: cx('is-item', 'st-' + m.st, m.ready && 'is-ready', m.staged && 'is-staged', m.result && 'is-result', m.logic && 'is-logic', inBar && 'has-bar', inBar && th.blocked && 'has-blocked-child', m.cls),
    attrs: { title: m.tip, ...(m.attrs || {}) }, badge, chips,
    label: m.label,
    title: m.title ? { text: m.title, html: m.titleHtml || null, onOpen: ctx.selectItem ? null : () => ctx.openItem(m.key) } : null,
    onOpen: openThread,
    onSelect: ctx.selectItem ? () => ctx.selectItem(m.key) : null,  // the main thread: a click picks the card, its thread opens on purpose
    bodyHtml: m.result ? m.bodyHtml : '', body, attach, tools,
    children: html`${!m.result && hasReplyBar ? html`<${ReplyBar} th=${th} onOpen=${openThread} />` : null}
      ${inBar ? diff : null}
      ${m.actions ? html`<${Actions} actions=${m.actions} ctx=${ctx} />` : null}
      ${asks.length ? html`<${AskRefs} asks=${asks} ctx=${ctx} />` : null}
      ${embedded.length ? html`<div class="msg-embedded">${embedded.map((em) => html`<${StoryBlock} key=${em.key} model=${em} ctx=${ctx} />`)}</div>` : null}`,
  };
  return html`<${Message} model=${model} ctx=${ctx} />`;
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
    ${m.outHtml ? html`<div class="ac-out msg-text is-full" dangerouslySetInnerHTML=${raw(m.outHtml)}></div>` : null}
    <${FileLinks} files=${m.files} cls="ac-files" ctx=${ctx} />
  </article>`;
}
