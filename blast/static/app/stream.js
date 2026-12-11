// The thread: blocks under one `.stream`. Switching task starts a fresh stream.
// blocks: [{ key, kind, model }] drawn by a component, or [{ key, html }] still drawn from markup.
import { h } from 'preact';
import { useState } from 'preact/hooks';
import { html } from './html.js';
import { Block } from './html-bridge.js';
import { messages } from './lib/models.js';
import { DaySep, Message, EventRow } from './blocks.js';
import { StoryBlock, AgentCard, ReplyBar } from './story.js';
import { DeliveryCard } from './delivery.js';
import { NeedsYou } from './right-timeline.js';
import { BuddyTurn, BuddyPending } from './buddy-workspace.js';
import { expand, drafts } from './store.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');
// "Needs you": the items waiting on a person, each a link to its thread. model: lib/thread.js needsYouModel
function NeedsBlock({ model, ctx }) {
  return html`<div class="needs-wrap"><${NeedsYou} needs=${model} onOpen=${ctx.openItem} /></div>`;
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
  const busy = m.st === 'running' && m.busy;
  const th = { label: open ? 'Hide thread' : m.members.length ? messages(m.members.length) : m.canReply ? 'Reply' : 'Show thread',
    busy, note: busy ? busy + ' working…' : m.st === 'waiting' ? 'waiting for its turn' : '' };
  const words = m.words.map((w) => html`<div key=${w.id} class="msg-text is-full conv-word" id=${open ? 'entry-' + w.id : null} dangerouslySetInnerHTML=${{ __html: w.html }}></div>`);
  const hasThread = m.members.length || m.canReply || m.instruction;
  const members = m.members.map((b) => h(KINDS[b.kind] || Block, KINDS[b.kind] ? { key: b.key, model: b.model, ctx } : { key: b.key, html: b.html }));
  const status = m.need ? html`<button type="button" class="msg-ask-ref is-open conv-need" onClick=${() => ctx.openItem(m.need.key)}>
        <i aria-hidden="true">!</i><span class="msg-ask-q">${m.need.title}</span><span class="msg-ask-go">${m.st === 'you' ? 'Answer' : 'Blocked'} ›</span></button>`
    : m.st === 'blocked' ? html`<div class="msg-wait conv-now">blocked</div>`
    : m.resultHtml ? html`<div class="msg-text is-full conv-result">✓ <span dangerouslySetInnerHTML=${{ __html: m.resultHtml }}></span></div>` : null;
  const model = {
    speaker: m.speaker, eid: m.eid, anchors: open ? [] : m.anchors, time: m.time, timeTitle: m.timeTitle,
    cls: cx('conv', 'st-' + m.st, open && 'conv-open'),
    attrs: { 'data-conv-state': m.st, 'data-conv-items': m.items.join(' ') },
    label: m.instruction,
    body: html`${m.handledWith ? html`<div class="msg-muted conv-with">handled together with “${m.handledWith}”</div>` : null}${m.instruction ? null : words}${status}`,
    children: html`${hasThread ? html`<${ReplyBar} th=${th} expanded=${open} onOpen=${() => expand.set(m.eid, !open)} />` : null}
      ${open ? html`<div class="msg-embedded">${m.instruction ? words : null}${members}
        ${m.canReply ? html`<${ConvReply} model=${m} ctx=${ctx} />` : null}</div>` : null}`,
  };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

const KINDS = { conv: Conv, sep: DaySep, msg: Message, evt: EventRow, story: StoryBlock, card: AgentCard,
  needs: NeedsBlock, delivery: DeliveryCard,
  buddy: BuddyTurn, 'buddy-pending': BuddyPending };

export function Stream({ blocks, taskId, emptyHtml, ctx }) {
  if (!blocks.length) return html`<${Block} key="empty" html=${emptyHtml} />`;
  return h('div', { class: 'stream', key: taskId }, blocks.map((b) => {
    const C = KINDS[b.kind];
    return C ? h(C, { key: b.key, model: b.model, ctx }) : h(Block, { key: b.key, html: b.html });
  }));
}
