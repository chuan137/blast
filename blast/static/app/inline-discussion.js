import { useEffect } from 'preact/hooks';
import { html } from './html.js';
import { consultations } from './store.js';
import { Topic } from './topic.js';
import { buddy, newConversationId, TopicComposer } from './buddy-workspace.js';

// Each explicit Ask starts a topic. Followups use the composer in the saved Topic.
export function InlineDiscussion({ ctx, target, anchorItem = target.item || '' }) {
  if (!ctx?.topicContext || ctx.insideTopic) return null;
  const { task, project } = ctx.topicContext();
  if (!task) return null;
  const file = target.kind === 'diff';
  const key = JSON.stringify([project, task.id, anchorItem, target.path]);
  const id = consultations.get(key);
  const topics = (ctx.topics || []).filter(t => t.anchorItem === anchorItem &&
    (!file || (t.target?.kind === 'diff' && t.target.path === target.path)));
  const saved = id && topics.some(t => t.id === id);
  useEffect(() => {
    if (saved && consultations.peek(key) === id) consultations.delete(key);
  }, [key, saved, id]);
  const open = id && !saved;
  const pending = open && buddy.pending.find(p => p.conversation_id === id);
  const close = () => consultations.delete(key);
  const nested = { ...ctx, insideTopic: true };
  return html`<div class="inline-discussion" data-about=${target.path || anchorItem}>
    ${topics.map(t => html`<${Topic} key=${t.id} model=${t} ctx=${nested} inline />`)}
    <button type="button" class="msg-btn is-ghost" data-act="ask-buddy" aria-expanded=${!!open}
      onClick=${open ? close : () => consultations.set(key, newConversationId())}>
      ${open ? 'Hide discussion' : topics.length ? 'Ask Buddy in a new topic' : 'Ask Buddy'}</button>
    ${pending ? html`<div class="bd-wait">${pending.question} · Buddy is thinking…</div>` : null}
    ${open ? html`<${TopicComposer} key=${id} ctx=${ctx} conversationId=${id} anchorItem=${anchorItem}
      target=${target} recipient="buddy" autoFocus onEscape=${close} />` : null}
  </div>`;
}
