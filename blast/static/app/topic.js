import { html } from './html.js';
import { StoryBlock } from './story.js';
import { buddy, BuddyTurn, BuddyPending, TopicComposer } from './buddy-workspace.js';

// The original run cards still own record anchors, prompts, files and navigation.
export function Topic({ model: m, ctx }) {
  const { blocks } = m;
  const agent = blocks[0].kind === 'buddy' ? 'Buddy' : blocks[0].model.role;
  const pending = buddy.pending.filter(p => p.conversation_id === m.id);
  return html`<details class="discussion-topic" data-topic=${m.id} open=${!m.activity}>
    <summary>
      <strong>${m.activity ? 'Task activity' : m.anchorItem || agent}</strong>
      <span>${m.title}</span>
      ${blocks.length > 1 ? html`<small>${blocks.length} turns</small>` : null}
    </summary>
    <div class="topic-turns">${blocks.map(b => b.kind === 'buddy'
      ? html`<${BuddyTurn} key=${b.key || b.model.key} model=${b.model} ctx=${ctx} />`
      : html`<${StoryBlock} key=${b.model.key} model=${b.model} ctx=${ctx} inTopic />`)}</div>
    ${pending.length ? html`<${BuddyPending} model=${{ pending }} />` : null}
    ${ctx.topicContext ? html`<${TopicComposer} key=${m.id} conversationId=${m.id} anchorItem=${m.anchorItem}
      replyTo=${m.replyTo} target=${m.target} recipient=${m.recipient} ctx=${ctx} />` : null}
  </details>`;
}
