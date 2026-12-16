// The thread: blocks under one `.stream`. Switching task starts a fresh stream.
// blocks: [{ key, kind, model }] drawn by a component, or [{ key, html }] still drawn from markup.
import { Topic } from './topic.js';
import { topicBlocks } from './lib/topics.js';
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

const KINDS = { topic: Topic, meeting: MeetingCard, policy: PolicyBlock, sep: DaySep, msg: Message, evt: EventRow, story: StoryBlock, card: AgentCard,
  needs: NeedsBlock, delivery: DeliveryCard,
  buddy: BuddyTurn, 'buddy-pending': BuddyPending };

export function Stream({ blocks, taskId, task, emptyHtml, ctx, buddyOnly }) {
  if (task) {
    blocks = topicBlocks(blocks, task);
    // Filtering chooses conversations. Keep the Planner handoff visible with the Buddy advice.
    if (buddyOnly) blocks = blocks.filter(b => b.kind === 'buddy-pending' || b.kind === 'policy' ||
      (b.kind === 'topic' && b.model.blocks.some(turn => turn.kind === 'buddy')));
    const topics = blocks.filter(b => b.kind === 'topic').map(b => b.model);
    ctx = { ...ctx, topics };
    // A worker or question rendered in this view owns its discussion, even when
    // embedded in a parent card. Other topics stay in the top-level stream.
    const visible = new Set();
    function includeItem(model) {
      if (model.result || !model.key) return;
      visible.add(model.key);
      for (const child of model.embedded || []) includeItem(child);
    }
    for (const b of blocks) if (b.kind === 'story') includeItem(b.model);
    for (const topic of topics) {
      if (visible.has(topic.anchorItem)) continue;
      for (const block of topic.blocks) {
        for (const q of block.model.questions || []) if (q.card) visible.add(q.key);
      }
    }
    const ids = new Set(topics.map(t => t.id));
    blocks = blocks.flatMap(b => {
      if (b.kind === 'topic' && ctx.topicContext && visible.has(b.model.anchorItem)) return [];
      if (b.kind !== 'buddy-pending') return [b];
      const pending = b.model.pending.filter(p => !ids.has(p.conversation_id) && !visible.has(p.anchor_item));
      return pending.length || b.model.error ? [{ ...b, model: { ...b.model, pending } }] : [];
    });
  }
  if (!blocks.length) return html`<${Block} key="empty" html=${emptyHtml} />`;
  return h('div', { class: 'stream', key: taskId }, blocks.map((b) => {
    const C = KINDS[b.kind];
    return C ? h(C, { key: b.key, model: b.model, ctx }) : h(Block, { key: b.key, html: b.html });
  }));
}
