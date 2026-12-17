// Task bookmarks: a turn is one Topic. Its id is stable on the server (docs/design/buddy-ui.md).
// `buddy:<b-id>` for a Buddy turn, `planner:<item key>` for a Planner conversation step.
import { html } from './html.js';
import { Icon } from './icons.js';

// The turn id of a Topic block, or '' when it has none yet (a pending question)
export function turnIdOf(block) {
  const m = block?.model || {};
  if (block?.kind === 'buddy') return m.turn && m.turn.id && !m.turn.pending ? 'buddy:' + m.turn.id : '';
  return m.key ? 'planner:' + m.key : '';
}

// Tell the server. The caller has already switched the button; a failure is reported to `ctx.bookmarkFailed`.
export function postBookmark(ctx, taskId, turn, on) {
  const c = ctx.topicContext ? ctx.topicContext() : null;
  const project = c ? c.project : ctx.project;
  return fetch('/api/tasks/bookmarks', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ project, task: taskId, turn_id: turn, on }) })
    .then(r => { if (!r.ok) throw new Error('HTTP ' + r.status); })
    .catch(() => { if (ctx.bookmarkFailed) ctx.bookmarkFailed(turn, on); });
}

// The tools on one Topic: the bookmark switch, and in the bookmark view a way back to the context
export function BookmarkTools({ turn, marked, onMark, context, onContext }) {
  if (!turn) return null;
  const label = marked ? '取消收藏' : '收藏这一轮';
  return html`<div class="topic-tools">
    ${context ? html`<button type="button" data-act="bookmark-context" title="查看上下文" aria-label="查看上下文"
      onClick=${() => onContext(turn)}><${Icon} name="branch" /></button>` : null}
    <button type="button" class=${'topic-bookmark' + (marked ? ' is-bookmarked' : '')} data-act="bookmark" aria-pressed=${marked ? 'true' : 'false'}
      title=${label} aria-label=${label} onClick=${() => onMark(turn, !marked)}><${Icon} name="bookmark" /></button>
  </div>`;
}

// One turn can draw as several blocks (the request, then the decision). Only the first carries the tools.
export function leadTurns(topics, marks) {
  if (!marks) return;
  const seen = new Set();
  marks.lead = new Set();
  for (const { block } of topics) {
    const turn = turnIdOf(block);
    if (turn && !seen.has(turn)) { seen.add(turn); marks.lead.add(block.key); }
  }
}
