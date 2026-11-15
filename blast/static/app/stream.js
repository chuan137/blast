// The thread: blocks under one `.stream`. Switching task starts a fresh stream.
// blocks: [{ key, kind, model }] drawn by a component, or [{ key, html }] still drawn from markup.
import { h } from 'preact';
import { html } from './html.js';
import { Block } from './html-bridge.js';
import { DaySep, Message, EventRow } from './blocks.js';
import { StoryBlock, PriorBlock, AgentCard } from './story.js';

const KINDS = { sep: DaySep, msg: Message, evt: EventRow, story: StoryBlock, prior: PriorBlock, card: AgentCard };

export function Stream({ blocks, taskId, emptyHtml, ctx }) {
  if (!blocks.length) return html`<${Block} key="empty" html=${emptyHtml} />`;
  return h('div', { class: 'stream', key: taskId }, blocks.map((b) => {
    const C = KINDS[b.kind];
    return C ? h(C, { key: b.key, model: b.model, ctx }) : h(Block, { key: b.key, html: b.html });
  }));
}
