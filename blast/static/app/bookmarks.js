// Task bookmarks: a turn is one Topic. Its id is stable on the server (docs/design/buddy-ui.md).
// `buddy:<b-id>` for a Buddy turn, `planner:<item key>` for a Planner conversation step.
import { useEffect, useState } from 'preact/hooks';
import { renderRich } from './lib/text.js';
import { html } from './html.js';
import { Icon } from './icons.js';

// The turn id of a Topic block, or '' when it has none yet (a pending question)
export function turnIdOf(block) {
  const m = block?.model || {};
  if (block?.kind === 'buddy') return m.turn && m.turn.id && !m.turn.pending ? 'buddy:' + m.turn.id : '';
  return m.key ? 'planner:' + m.key : '';
}

export function answerIdOf(block) {
  return block.kind === 'buddy' && block.model.turn?.answer && turnIdOf(block)
    ? 'answer:' + block.model.turn.id : '';
}

export function markedIds({ block }, set) {
  return [turnIdOf(block), answerIdOf(block)].filter(id => id && set.has(id));
}

// Tell the server. The caller has already switched the button; a failure is reported to `ctx.bookmarkFailed`.
export function postBookmark(ctx, taskId, turn, on) {
  const c = ctx.topicContext ? ctx.topicContext() : null;
  const project = c ? c.project : ctx.project;
  return fetch('/api/tasks/bookmarks', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ project, task: taskId, turn_id: turn, on }) })
    .then(r => { if (!r.ok) throw new Error('HTTP ' + r.status); return true; })
    .catch(() => { if (ctx.bookmarkFailed) ctx.bookmarkFailed(turn, on); });
}

// The tools on one Topic: the bookmark switch, and in the bookmark view a way back to the context
export function BookmarkTools({ turn, marked, onMark, context, onContext }) {
  if (!turn) return null;
  const answer = turn.startsWith('answer:');
  const label = marked ? '取消收藏' : answer ? '收藏这条回答' : '收藏这一轮';
  return html`<div class="topic-tools">
    ${context ? html`<button type="button" data-act="bookmark-context" title="查看上下文" aria-label="查看上下文"
      onClick=${() => onContext(turn)}><${Icon} name="branch" /></button>` : null}
    <button type="button" class=${'topic-bookmark' + (marked ? ' is-bookmarked' : '')} data-act=${answer ? 'bookmark-answer' : 'bookmark'} aria-pressed=${marked ? 'true' : 'false'}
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

// A project-wide reading list. Keep task actions in the original conversation.
export function BookmarkPage({ project, tasks, topicsFor, open, removed }) {
  const [rows, setRows] = useState(null);
  const [error, setError] = useState(false);
  useEffect(() => {
    let active = true;
    fetch('/api/tasks/bookmarks?scope=project&project=' + encodeURIComponent(project))
      .then(r => { if (!r.ok) throw new Error(); return r.json(); })
      .then(data => {
        if (!active) return;
        const byId = new Map(tasks.map(t => [t.id, t]));
        const topics = new Map();
        setRows(data.bookmarks.map(row => {
          const task = byId.get(row.task);
          const title = task?.title || row.task;
          if (!task || !row.turn.startsWith('planner:')) return { ...row, title };
          if (!topics.has(task)) topics.set(task, topicsFor(task));
          const parts = topics.get(task).filter(t => turnIdOf(t.block) === row.turn);
          const lines = parts.map(({ block: { model: m } }) =>
            m.activity === 'request' ? m.prompt : m.title || m.note);
          return { ...row, title, anchor: parts[0]?.topic.anchorItem,
            answer: lines.filter(Boolean).join('\n\n') || row.turn.slice(8) };
        }));
        setError(false);
      }).catch(() => { if (active) setError(true); });
    return () => { active = false; };
  }, [project, tasks]);
  const remove = async row => {
    const ok = await postBookmark({ project }, row.task, row.turn, false);
    if (!ok) { setError(true); return; }
    setRows(list => list.filter(r => r.task !== row.task || r.turn !== row.turn));
    removed(row);
  };
  return html`<section class="bookmark-page">
    ${error && html`<p role="alert">收藏同步失败，请重试。</p>`}
    ${!rows && !error && html`<p class="stream-empty">正在加载收藏…</p>`}
    ${rows?.length === 0 && html`<p class="stream-empty">这个项目还没有收藏。点击 Buddy 回答旁的书签即可收藏。</p>`}
    ${rows?.map(row => html`<article key=${row.task + '/' + row.turn} class="saved-entry">
      <header><span>${row.title} · ${row.turn.startsWith('planner:') ? 'Planner' : row.question ? 'Buddy 对话' : 'Buddy 回答'}</span>
        <button type="button" onClick=${() => open(row)}>查看上下文</button>
        <button type="button" onClick=${() => remove(row)}>取消收藏</button>
      </header>
      ${row.question && html`<strong>${row.question}</strong>`}
      <div class="msg-text is-full rich" dangerouslySetInnerHTML=${{ __html: renderRich(String(row.answer || '')) }}></div>
    </article>`)}
  </section>`;
}
