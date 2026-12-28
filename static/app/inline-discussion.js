import { html } from './html.js';
import { consultations } from './store.js';
import { Topic } from './topic.js';
import { newConversationId, TopicComposer } from './buddy-workspace.js';

// Item conversations use the branch dock. Only a file diff owns a local input.
export function InlineDiscussion({ ctx, target, anchorItem = target.item || '' }) {
  if (!ctx?.topicContext || ctx.insideTopic) return null;
  const { task, project } = ctx.topicContext();
  if (!task) return null;
  const topics = (ctx.topics || []).filter(({ topic: t }) => t.anchorItem === anchorItem &&
    t.target?.kind === 'diff' && t.target.path === target.path);
  const nested = { ...ctx, insideTopic: true };
  const history = topics.map(t => html`<${Topic} key=${t.block.key} model=${t} ctx=${nested} />`);
  const key = JSON.stringify([project, task.id, anchorItem, target.path]);
  const id = consultations.get(key);
  const previous = topics.filter(t => t.block.kind === 'buddy').at(-1)?.topic.id;
  const open = !!id;
  const close = () => consultations.delete(key);
  return html`<div class="inline-discussion" data-about=${target.path || anchorItem}>
    ${history}
    <button type="button" class="msg-btn is-ghost" data-act="ask-buddy" aria-expanded=${!!open}
      onClick=${open ? close : () => consultations.set(key, previous || newConversationId())}>
      ${open ? 'Hide discussion' : 'Ask Buddy'}</button>
    ${open ? html`<${TopicComposer} key=${id} ctx=${ctx} conversationId=${id} anchorItem=${anchorItem}
      target=${target} onSent=${close} autoFocus onEscape=${close} />` : null}
  </div>`;
}
