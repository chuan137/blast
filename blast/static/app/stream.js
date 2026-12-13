// The thread: blocks under one `.stream`. Switching task starts a fresh stream.
// blocks: [{ key, kind, model }] drawn by a component, or [{ key, html }] still drawn from markup.
import { h } from 'preact';
import { MeetingCard } from './rooms.js';
import { PolicyCard } from './policy-card.js';
import { html } from './html.js';
import { Block } from './html-bridge.js';
import { DaySep, Message, EventRow } from './blocks.js';
import { StoryBlock, AgentCard } from './story.js';
import { DeliveryCard } from './delivery.js';
import { NeedsYou } from './right-timeline.js';
import { BuddyTurn, BuddyPending } from './buddy-workspace.js';

// "Needs you": the items waiting on a person, each a link to its thread. model: lib/thread.js needsYouModel
function NeedsBlock({ model, ctx }) {
  return html`<div class="needs-wrap"><${NeedsYou} needs=${model} onOpen=${ctx.openItem} /></div>`;
}

function PolicyBlock({ model, ctx }) {
  return html`<${PolicyCard} taskId=${model.task} request=${model} ctx=${ctx} />`;
}

const KINDS = { meeting: MeetingCard, policy: PolicyBlock, sep: DaySep, msg: Message, evt: EventRow, story: StoryBlock, card: AgentCard,
  needs: NeedsBlock, delivery: DeliveryCard,
  buddy: BuddyTurn, 'buddy-pending': BuddyPending };

export function Stream({ blocks, taskId, emptyHtml, ctx }) {
  if (!blocks.length) return html`<${Block} key="empty" html=${emptyHtml} />`;
  return h('div', { class: 'stream', key: taskId }, blocks.map((b) => {
    const C = KINDS[b.kind];
    return C ? h(C, { key: b.key, model: b.model, ctx }) : h(Block, { key: b.key, html: b.html });
  }));
}
