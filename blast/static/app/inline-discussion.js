import { html } from './html.js';
import { consultations } from './store.js';
import { Topic } from './topic.js';
import { buddy, newConversationId, TopicComposer } from './buddy-workspace.js';

// Reopen the latest Buddy conversation for this item or file.
export function InlineDiscussion({ ctx, target, anchorItem = target.item || '' }) {
  if (!ctx?.topicContext || ctx.insideTopic) return null;
  const { task, project } = ctx.topicContext();
  if (!task) return null;
  const file = target.kind === 'diff';
  const key = JSON.stringify([project, task.id, anchorItem, target.path]);
  const id = consultations.get(key);
  const topics = (ctx.topics || []).filter(({ topic: t }) => t.anchorItem === anchorItem &&
    (file ? t.target?.kind === 'diff' && t.target.path === target.path : t.target?.kind !== 'diff'));
  const previous = topics.filter(t => t.block.kind === 'buddy').at(-1)?.topic.id;
  const open = !!id;
  const pending = open && buddy.pending.find(p => p.conversation_id === id);
  const close = () => consultations.delete(key);
  const nested = { ...ctx, insideTopic: true };
  return html`<div class="inline-discussion" data-about=${target.path || anchorItem}>
    ${topics.map(t => html`<${Topic} key=${t.block.key} model=${t} ctx=${nested} inline />`)}
    <button type="button" class="msg-btn is-ghost" data-act="ask-buddy" aria-expanded=${!!open}
      onClick=${open ? close : () => consultations.set(key, previous || newConversationId())}>
      ${open ? 'Hide discussion' : 'Ask Buddy'}</button>
    ${pending ? html`<div class="bd-wait">${pending.question} · Buddy is thinking…</div>` : null}
    ${open ? html`<${TopicComposer} key=${id} ctx=${ctx} conversationId=${id} anchorItem=${anchorItem}
      target=${target} onSent=${close} autoFocus onEscape=${close} />` : null}
  </div>`;
}
