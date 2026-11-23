// The plan thread's blocks: one per work item (earlier attempts live in its thread), plus the card for
// a run that belongs to no item. The page script builds each model; these draw it, keep the
// open/closed choices and the reply being typed in the store, and call back for anything
// that reaches the server.
import { html } from './html.js';
import { expand } from './store.js';
import { Icon } from './icons.js';
import { Message, SpeakerName } from './blocks.js';
import { fmtClock } from './lib/index.js';
import { FileLinks } from './file-link.js';
import { HumanCard } from './question-card.js';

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

// One work item of the main thread: the unified Message row (blocks.js) with the item's state as its badge
// and its outcome, attachments and replies in the row's slots.
export function StoryBlock({ model: m, ctx }) {
  const embedded = m.embedded || [];
  const speaker = m.ask ? { person: false, name: m.ask.name || 'agent', hue: m.ask.hue, title: m.model || m.ask.name || 'agent' }
    : { person: false, name: m.role || 'result', hue: m.hue, title: m.model || m.role || 'result' };
  const chips = [];
  if (m.ask) chips.push({ label: m.ask.verb, cls: 'is-ask' });
  if (m.tag) chips.push({ label: m.tag, cls: 'is-tag' });
  if (m.bad) chips.push({ label: m.bad, cls: 'is-bad' });
  // the thread: its reply count (the last reply's time in the tip) and its live note; the whole row opens it
  const th = m.thread;
  if (th && th.label) chips.push({ label: th.label, cls: 'is-replies', tip: th.lastTs ? 'last reply ' + fmtClock(th.lastTs) : null });
  if (th && th.note) chips.push({ label: th.note, cls: 'is-blue' });
  if (m.res) m.res.chips.forEach((x) => chips.push({ label: x.label, code: x.sha, cls: cx('is-' + x.kind, x.cls), tip: x.tip }));
  // a running item says so once, in its `working` chip (models.js tag): no dots badge beside it
  const badge = m.mark && m.st !== 'done' && !m.running ? { label: m.mark, cls: 'is-' + m.st, title: m.stateTip } : null;
  const diff = m.diff ? html`<button type="button" class="msg-diff" data-diff=${m.diff.item} title="Open this diff in the Changes tab"
    onClick=${() => ctx.openDiff(m.diff.item)}>± ${m.diff.files} · <span class="dv-a">+${m.diff.added}</span> <span class="dv-d">−${m.diff.deleted}</span></button>` : null;
  const attach = (m.files && m.files.length) || diff || m.res ? html`<div class="msg-attach">
    <${FileLinks} files=${m.files} cls="msg-files" ctx=${ctx} />${diff}${m.res ? html`<${ResultFoot} res=${m.res} ctx=${ctx} />` : null}</div>` : null;
  const body = html`${m.card ? html`<div class="msg-text is-full msg-card"><${HumanCard} task=${m.card.task} item=${m.card.item} thread=${m.card.thread} ctx=${ctx} inThread=${false} hideGoal=${true} /></div>` : null}
    ${m.answer ? html`<div class="msg-answer"><${SpeakerName} speaker=${m.answer.speaker} /><div class="msg-text is-full" dangerouslySetInnerHTML=${raw(m.answer.bodyHtml)}></div></div>` : null}`;
  const tools = [];
  if (m.acts && m.acts.reply) tools.push({ icon: 'reply', label: 'Reply in thread', act: 'reply', onClick: () => ctx.openItem(m.thread ? m.thread.key : m.key, { focus: true }) });
  if (m.acts && m.acts.session) tools.push({ icon: 'copy', title: 'Copy session: ' + m.acts.session, act: 'session', onClick: () => ctx.copyText(m.acts.session) });
  if (m.diff) tools.push({ icon: 'file', title: 'Open this diff in the Changes tab', act: 'diff', onClick: () => ctx.openDiff(m.diff.item) });
  const model = {
    speaker, eid: m.eid, anchors: m.anchors, isNew: m.isNew, time: m.meta, timeTitle: m.metaTip, stats: m.stats,
    cls: cx('is-item', 'st-' + m.st, m.ready && 'is-ready', m.result && 'is-result', m.logic && 'is-logic', m.cls),
    attrs: { title: m.tip, ...(m.attrs || {}) }, badge, chips,
    title: { text: m.title, onOpen: () => ctx.openItem(m.key) },
    onOpen: () => (th && (th.label || th.reply) ? ctx.openItem(th.key, th.reply ? { focus: !th.label } : undefined) : ctx.openItem(m.key)),
    bodyHtml: m.bodyHtml, body, attach, tools,
    children: html`${m.actions ? html`<${Actions} actions=${m.actions} ctx=${ctx} />` : null}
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
