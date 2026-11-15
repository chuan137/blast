// The thread: blocks under one `.stream`. Switching task starts a fresh stream.
// blocks: [{ key, kind, model }] drawn by a component, or [{ key, html }] still drawn from markup.
import { h } from 'preact';
import { html } from './html.js';
import { Block } from './html-bridge.js';
import { DaySep, Message, EventRow } from './blocks.js';
import { StoryBlock, PriorBlock, AgentCard, QuestionBlock } from './story.js';
import { NeedsYou } from './right-timeline.js';
import { Composer } from './composer.js';

// "Needs you": the items waiting on a person, each a link to its thread. model: lib/thread.js needsYouModel
function NeedsBlock({ model, ctx }) {
  return html`<div class="needs-wrap"><${NeedsYou} needs=${model} onOpen=${ctx.openItem} /></div>`;
}

// "Message the planner": a task-level message at the end of the timeline.
// model: { draftKey, disabled, note }; ctx.messagePlanner(text) -> Promise<boolean>
function PlannerBox({ model: m, ctx }) {
  return html`<div class="planner-box">
    <div class="planner-box-l">Message the planner</div>
    <${Composer} draftKey=${m.draftKey} compact=${true} disabled=${m.disabled} note=${m.note}
      placeholder="A task-level message: the next planner run reads it…"
      buttons=${[{ act: 'message', label: 'Send', kind: 'primary', title: m.disabled ? m.note : 'Send to the planner' }]}
      onAction=${(act, text) => ctx.messagePlanner(text)} candidates=${null} />
  </div>`;
}

const KINDS = { sep: DaySep, msg: Message, evt: EventRow, story: StoryBlock, prior: PriorBlock, card: AgentCard, question: QuestionBlock,
  needs: NeedsBlock, planner: PlannerBox };

export function Stream({ blocks, taskId, emptyHtml, ctx }) {
  if (!blocks.length) return html`<${Block} key="empty" html=${emptyHtml} />`;
  return h('div', { class: 'stream', key: taskId }, blocks.map((b) => {
    const C = KINDS[b.kind];
    return C ? h(C, { key: b.key, model: b.model, ctx }) : h(Block, { key: b.key, html: b.html });
  }));
}
