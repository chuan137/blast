// The plan thread's blocks: one per work item (earlier attempts live in its thread), plus the card for
// a run that belongs to no item. The page script builds each model; these draw it, keep the
// open/closed choices and the reply being typed in the store, and call back for anything
// that reaches the server.
import { html } from './html.js';
import { showVal } from './lib/fields.js';
import { Icon } from './icons.js';
import { Message, RunProgress, stateText, SpeakerName, runTools } from './blocks.js';
import { fmtClock, plural } from './lib/index.js';
import { FileLinks } from './file-link.js';
import { CardAttachments, MessageSource, InputForm, OutputForm } from './item-io.js';
import { statusChips } from './field-value.js';
import { useTick } from './hooks.js';
import { fmtSpan } from './lib/thread.js';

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

// Live elapsed time of a running item, shown in its reply bar (replaces the old "正在执行" line).
function Elapsed({ since }) {
  useTick(1000);
  return html`<time class="msg-reply-elapsed">${fmtSpan(Math.max(1, Date.now() / 1000 - since))}</time>`;
}

// Who filled a question card: a person's own answer, or someone answering for them.
const answeredLabel = (by) => !by || /^human$/i.test(by) ? '已回答' : /^lead$/i.test(by) ? 'Lead 替你回答' : by + ' 代答';

// The Slack-style reply bar under an item's summary: participant mini-avatars, "N replies", last time, and live status.
export function ReplyBar({ th, onOpen, expanded }) {
  if (!th || (!th.label && !th.note && !th.blocked)) return null;
  const people = th.people || [];
  const tip = 'Open the thread' + (th.lastTs ? ' · last reply ' + fmtClock(th.lastTs) : '');
  return html`<button type="button" class=${cx('msg-replies', th.waiting && 'is-waiting', th.blocked && 'is-blocked')} title=${tip} aria-expanded=${expanded} onClick=${(e) => { e.stopPropagation(); if (onOpen) onOpen(e); }}>
    ${people.length ? html`<span class="msg-reply-avatars" aria-hidden="true">${people.map((p, i) => html`
      <span key=${(p.name || '') + i} class=${cx('msg-reply-av', p.waiting && 'is-waiting', !p.person && (p.busy ?? p.name === th.busy) && 'is-busy')} style=${'--hue: ' + (p.person ? 'var(--person)' : p.hue)} title=${p.tip || p.name}>
        ${p.person ? (p.name === 'you' ? html`<${Icon} name="person" />` : String(p.name || '?').slice(0, 2).toUpperCase()) : p.initials || String(p.name || '?').charAt(0).toUpperCase()}
      </span>`)}</span>` : null}
    ${th.blocked ? html`<span class="msg-reply-state">${th.blocked} is <em>blocked</em></span>` : null}
    ${th.label ? html`<span class="msg-reply-count">${th.label}</span>` : null}
    ${th.lastTs && th.label ? html`<span class="msg-reply-time">${fmtClock(th.lastTs)}</span>` : null}
    ${th.note ? html`<span class=${cx('msg-reply-note', th.label && th.busy && !th.since && th.note === th.busy + ' 运行中' && 'is-live')}>${th.note}${th.since ? html` <${Elapsed} since=${th.since} />` : null}</span>` : null}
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
export function StoryBlock({ model: m, ctx, inline = false }) {
  // an open question is a card of its own: no avatar, name or chips, just the question and its options
  if (m.card) {
    return html`<div class="qc-solo" data-eid=${m.eid}>
      <${OutputForm} mode="editable" inputs=${html`<${InputForm} inlineRefs io=${m.io} ctx=${ctx} density="compact" />`} task=${m.card.task} item=${m.card.item} thread=${m.card.thread} ctx=${ctx} inThread=${false} hideGoal=${false} /></div>`;
  }
  const embedded = m.embedded || [];
  const asks = m.asks || [];
  const speaker = m.container ? m.container : m.ask ? { person: false, name: m.ask.name || 'agent', hue: m.ask.hue, title: m.model || m.ask.name || 'agent' }
    : m.speaker ? m.speaker : { person: false, name: m.role || 'result', hue: m.hue, title: m.model || m.role || 'result' };
  const chips = [];
  if (m.ask) chips.push({ label: m.ask.verb, cls: 'is-ask' });
  if (m.tag) chips.push({ label: m.tag, cls: 'is-tag' });
  if (m.owner) chips.push({ label: 'With ' + m.owner, cls: 'is-tag' });
  if (m.bad) chips.push({ label: m.bad, cls: 'is-bad' });
  chips.push(...statusChips(m.fields));
  // on the main thread a running step with nothing said yet gets the same block as a thread with messages
  // A turn opens the same thread at a specific record. Its item-wide reply count is out of scope.
  const turnCard = !!m.thread?.replyTo;
  // a running item always keeps its reply bar, with the busy avatar and how long it has run; the old "正在执行" line is gone
  const solo = !!(!m.steps?.length && ctx.selectItem && m.running && !(m.thread && (m.thread.label || m.thread.note)));
  const since = m.progress?.started || 0;
  const th = solo && !turnCard ? { key: m.key, label: '', lastTs: 0, busy: speaker.name, note: speaker.name + ' 运行中', since,
    people: [{ name: speaker.name, hue: speaker.hue, person: false }] }
    : m.thread && since && m.thread.busy && !turnCard ? { ...m.thread, since } : m.thread;
  // a running item says so once, in its `working` chip (models.js tag): no dots badge beside it; an open question already shows `asks you`
  const badge = m.mark && m.st !== 'done' && !m.running && !(m.ask && m.st === 'you') ? { label: m.mark, cls: 'is-' + m.st, title: m.stateTip } : null;
  const hasReplyBar = !turnCard && !!(th && (th.label || th.note || th.blocked));
  const inBar = !!(ctx.selectItem && hasReplyBar);
  const diff = m.diff ? html`<${DiffPill} diff=${m.diff} onOpen=${ctx.openDiff} />` : null;
  const attach = html`<${CardAttachments} compact inputForm=${m.io?.inputForm} bodyFields=${m.bodyFields} rows=${m.fields} refs=${[...(m.io?.refs || []), ...(m.outputRefs || [])]}
    files=${m.files} diff=${diff} single=${inBar} ctx=${ctx} />`;
  const hasQa = !!(m.answers && m.answers.length) || !!m.declined || !!m.dropped;
  const usePreview = !m.card && (m.bodyHtml || hasQa || m.processing || m.running || (m.bodyFields && m.bodyFields.length));
  // a finished survey is its conclusion and its file on the main line; the findings are in its thread
  const brief = !inline && m.role === 'explorer' && m.st === 'done';
  const report = !m.progress?.summary && m.bodyHtml ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(m.bodyHtml)}></div>` : null;
  const body = usePreview ? html`<div class="msg-thread-preview">
      ${m.dropped ? html`<div class="msg-text is-full msg-qa-list"><span class="msg-qa-chip is-declined" data-dropped="1"><i class="msg-qa-no" aria-hidden="true">✕</i><b class="msg-qa-v">已放弃</b>${m.dropped.reason ? html`<span class="msg-qa-k">: ${m.dropped.reason}</span>` : null}</span></div>`
        : m.declined ? html`<div class="msg-text is-full msg-qa-list"><span class="msg-qa-chip is-declined" data-declined="1"><i class="msg-qa-no" aria-hidden="true">✕</i><b class="msg-qa-v">已拒绝</b></span></div>`
        : hasQa ? html`<${OutputForm} mode=${inline ? 'full' : 'compact'} answers rows=${m.answers} ctx=${ctx} />` : null}
      ${brief ? html`<div class="stream-quiet">${report}<${OutputForm} mode="compact" rows=${m.bodyFields} ctx=${ctx} /></div>` : m.foldPlan && report ? html`<details class="plan-details"><summary>查看计划</summary>${report}</details>` : report}
      ${m.progress && !(inBar && th.busy) ? html`<${RunProgress} ...${m.progress} />` : null}
      ${brief ? null : html`<${OutputForm} mode="compact" rows=${m.bodyFields} ctx=${ctx} />`}
      ${m.processing ? html`<div class="msg-wait is-processing" data-processing="1"><${Icon} name="dots" /> <span>${m.processing}</span></div>` : null}
      ${m.running && !m.progress && !m.steps?.length && !solo && !(inBar && th.busy) ? html`<div class="msg-wait"><${Icon} name="dots" /> <span class="msg-muted">${m.runningText || '运行中…'}</span></div>` : null}
    </div>`
    : html`${m.answer ? html`<div class="msg-answer"><${SpeakerName} speaker=${m.answer.speaker} /><div class="msg-text is-full" dangerouslySetInnerHTML=${raw(m.answer.bodyHtml)}></div></div>` : null}`;
  const threadKey = th?.key || m.key;
  const openThread = threadKey ? () => {
    const opts = th?.replyTo ? { turn: th.turn, replyTo: th.replyTo } : th?.reply ? { focus: !th.label } : undefined;
    if (!opts && ctx.openThread) return ctx.openThread(threadKey);
    return ctx.openItem(threadKey, opts);
  } : null;
  if (inline) {
    const content = html`
      <button type="button" class="msg-sys-btn" onClick=${openThread}>${m.title}</button>
      <${InputForm} io=${m.io} ctx=${ctx} density="compact" />
      ${body}${attach}
      ${m.actions ? html`<${Actions} actions=${m.actions} ctx=${ctx} />` : null}`;
    const answered = m.answers?.length && !m.declined && !m.dropped;
    return html`<section data-eid=${m.eid}>
      ${anchors(m.anchors)}
      ${answered ? html`<details class="plan-details planner-answers">
        <summary>${answeredLabel(m.answeredBy)} ${m.answers.length} 项 · ${m.answers.map(({ f, value }) => f.name + ' = ' + showVal(value)).join(' · ')}</summary>
        ${content}
      </details>` : content}
    </section>`;
  }
  const extra = [];
  // the main thread picks a card on click; its messages open from this tool (or the replies row, a double click, Enter)
  if (openThread && ctx.selectItem && !turnCard) extra.push({ icon: 'messages', title: 'Open the messages (Enter)', act: 'open', onClick: openThread });
  if (m.acts && m.acts.reply) extra.push({ icon: 'reply', label: 'Reply in thread', act: 'reply', onClick: () => ctx.openItem(m.thread ? m.thread.key : m.key, { focus: true }) });
  const tools = runTools({ quoteKey: m.mentionKey, promptRef: m.acts && m.acts.prompt, sessionCmd: m.acts && m.acts.session, extra }, ctx);
  const source = html`<${MessageSource} source=${m.source} ctx=${ctx} />`;
  const model = {
    speaker, statKey: m.key, eid: m.eid, anchors: m.anchors, isNew: m.isNew, time: m.meta, timeTitle: m.metaTip, stats: m.stats,
    cls: cx(m.key && 'is-item', 'st-' + m.st, m.ready && 'is-ready', m.staged && 'is-staged', m.logic && 'is-logic', inBar && 'has-bar', inBar && th.blocked && 'has-blocked-child', m.cls),
    attrs: { title: m.tip, ...(m.attrs || {}), ...(turnCard ? {
      tabIndex: 0, role: 'link', onKeyDown: e => {
        if (e.target === e.currentTarget && e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); openThread(); }
      },
    } : {}) }, badge, chips,
    label: m.label,
    title: m.title ? { text: m.title, html: m.titleHtml || null, onOpen: ctx.selectItem ? null : openThread } : null,
    onOpen: openThread,
    onSelect: m.key && ctx.selectItem && !turnCard ? () => ctx.selectItem(m.key) : null,  // the main thread: a click picks the card, its thread opens on purpose
    body: html`${source}<${InputForm} io=${m.io} ctx=${ctx} density="compact" />
      ${m.steps?.length ? html`<div class="flow-steps">${m.steps.map(step => html`
        <button type="button" key=${step.key} data-step=${step.key} title=${step.title} onClick=${() => ctx.openItem(step.key)}>
          <strong>${step.key}</strong><span>${step.title}</span><small class=${'st-' + step.state}>${stateText(step.state)}</small>
        </button>
        ${step.progress ? html`<${RunProgress} ...${step.progress} />` : null}`)}</div>` : null}${body}`, attach, tools,
    children: html`${m.questions?.map(q => html`<div class="planner-question" key=${q.key}>
      <${StoryBlock} model=${q} ctx=${ctx} inline />
    </div>`)}
      ${hasReplyBar ? html`<${ReplyBar} th=${th} onOpen=${openThread} />` : null}
      ${ctx.openThread && !turnCard && th?.replyCount ? html`<span class="msg-thread-replies">${th.replyCount} 条回复</span>` : null}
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
      ${m.working ? html`<${Icon} name="dots" /><span class="ac-model">运行中</span>` : null}
      ${m.bad ? html`<span class="ac-bad">${m.bad}</span>` : null}
      <span class="ac-meta">${m.meta}</span></header>
    ${m.outHtml ? html`<div class="ac-out msg-text is-full" dangerouslySetInnerHTML=${raw(m.outHtml)}></div>` : null}
    <${FileLinks} files=${m.files} cls="ac-files" ctx=${ctx} />
  </article>`;
}

export function DiffPill({ diff, onOpen, title = 'Open this diff in the Changes tab' }) {
  const files = typeof diff.files === 'number' ? diff.files + ' 个文件' : diff.files;
  return html`<button type="button" class="msg-diff" data-diff=${diff.item} title=${title}
    onClick=${() => onOpen(diff.item)}>± ${diff.turn ? 'turn ' + diff.turn + ' · ' + files
      : html`${files} · <span class="dv-a">+${diff.added}</span> <span class="dv-d">−${diff.deleted}</span>`}</button>`;
}
