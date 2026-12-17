// The thread: blocks under one `.stream`. Switching task starts a fresh stream.
// blocks: [{ key, kind, model }] drawn by a component, or [{ key, html }] still drawn from markup.
import { Topic, withHistory } from './topic.js';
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

// "Needs you": the items waiting on a person, each a link to its thread. model: lib/thread.js needsYouModel
function NeedsBlock({ model, ctx }) {
  return html`<div class="needs-wrap"><${NeedsYou} needs=${model} onOpen=${ctx.openItem} /></div>`;
}

function PolicyBlock({ model, ctx }) {
  return html`<${PolicyCard} taskId=${model.task} request=${model} ctx=${ctx} />`;
}

const KINDS = { topic: Topic, meeting: MeetingCard, policy: PolicyBlock, sep: DaySep, msg: Message, evt: EventRow, story: StoryBlock, card: AgentCard,
  needs: NeedsBlock, delivery: DeliveryCard };

export function Stream({ blocks, taskId, task, emptyHtml, ctx, buddyOnly }) {
  if (task || blocks.some(b => b.kind === 'buddy')) {
    blocks = topicBlocks(blocks, task || {});
    // Filtering chooses conversations. Keep the Planner handoff visible with the Buddy advice.
    if (buddyOnly) blocks = blocks.filter(b => b.kind === 'policy' ||
      (b.kind === 'topic' && b.model.topic.hasBuddy));
    // Item conversations live in their subthread. The Buddy filter explicitly includes all consultations.
    const inSubthread = key => key && ctx.topicContext && !buddyOnly;
    blocks = blocks.filter(b => b.kind !== 'topic' || !inSubthread(b.model.topic.anchorItem));
  }
  if (!blocks.length) return html`<${Block} key="empty" html=${emptyHtml} />`;
  const draw = b => {
    const C = KINDS[b.kind];
    return C ? h(C, { key: b.key, model: b.model, ctx }) : h(Block, { key: b.key, html: b.html });
  };
  // The result is pinned to the bottom, even for consultations sent after closure.
  const advances = b => b.kind === 'story' && !b.model.logic && !b.model.result && !b.model.staged &&
    ['running', 'done', 'blocked', 'you'].includes(b.model.st);
  return h('div', { class: 'stream', key: taskId }, buddyOnly ? blocks.map(draw)
    : withHistory(blocks, b => b.kind === 'topic' && b.model, advances, draw));
}
