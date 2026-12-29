// The thread: blocks under one `.stream`. Switching task starts a fresh stream.
// blocks: [{ key, kind, model }] drawn by a component, or [{ key, html }] still drawn from markup.
import { Topic, withHistory, quietRows } from './topic.js';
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
import { useRef, useState } from 'preact/hooks';
import { markedIds, postBookmark, leadTurns } from './bookmarks.js';

// "Needs you": the items waiting on a person, each a link to its thread. model: lib/thread.js needsYouModel
function NeedsBlock({ model, ctx }) {
  return html`<div class="needs-wrap"><${NeedsYou} needs=${model} onOpen=${ctx.openItem} /></div>`;
}

function PolicyBlock({ model, ctx }) {
  return html`<${PolicyCard} taskId=${model.task} request=${model} ctx=${ctx} />`;
}

const KINDS = { topic: Topic, meeting: MeetingCard, policy: PolicyBlock, sep: DaySep, msg: Message, evt: EventRow, story: StoryBlock, card: AgentCard,
  needs: NeedsBlock, delivery: DeliveryCard };

export function Stream({ blocks, taskId, task, emptyHtml, ctx, buddyOnly, bookmarks, bookmarkedOnly }) {
  // The marked turns follow the prop; a click switches them here at once while the server is told.
  const mine = useRef({ src: null, set: new Set() });
  const [, redraw] = useState(0);
  if (mine.current.src !== bookmarks || !mine.current.src) mine.current = { src: bookmarks, set: new Set(bookmarks || []) };
  const set = mine.current.set;
  const marks = bookmarks ? { has: t => set.has(t), set: (t, on) => {
    if (on) set.add(t); else set.delete(t);
    if (ctx.bookmarked) ctx.bookmarked(t, on);
    redraw(n => n + 1);
    postBookmark(ctx, taskId, t, on);
  } } : null;
  const isMarked = t => !!t && t.block && markedIds(t, set).length > 0;
  // The result is pinned to the bottom, even for consultations sent after closure.
  const advances = b => b.kind === 'story' && !b.model.logic && !b.model.result && !b.model.staged &&
    ['running', 'done', 'blocked', 'you'].includes(b.model.st);
  const count = rows => new Set(rows.flatMap(t => markedIds(t, set))).size;
  if (task || blocks.some(b => b.kind === 'buddy')) {
    blocks = topicBlocks(blocks, task || {});
    leadTurns(blocks.filter(b => b.kind === 'topic').map(b => b.model), marks);
    // Filtering chooses conversations. Keep the Planner handoff visible with the Buddy advice.
    if (buddyOnly && !bookmarkedOnly) blocks = blocks.filter(b => b.kind === 'policy' ||
      (b.kind === 'topic' && b.model.topic.hasBuddy));
    // Item conversations live in their subthread. The Buddy filter explicitly includes all consultations.
    const inSubthread = key => key && ctx.topicContext && !buddyOnly && !bookmarkedOnly;
    blocks = blocks.filter(b => b.kind !== 'topic' || !inSubthread(b.model.topic.anchorItem));
    // The bookmark view keeps the work card each marked turn follows, so the groups stay in their original order.
    if (bookmarkedOnly) {
      const keep = new Set();
      let card = null;
      for (const b of blocks) {
        if (advances(b)) card = b;
        else if (b.kind === 'topic' && isMarked(b.model)) { if (card) keep.add(card); keep.add(b); }
      }
      blocks = blocks.filter(b => keep.has(b));
    }
  }
  if (bookmarkedOnly && !blocks.length) {
    return html`<div class="stream-empty" key=${'bookmarks:' + taskId} data-empty="bookmarks">还没有收藏。把鼠标移到对话上，点书签图标即可收藏。</div>`;
  }
  if (!blocks.length) return html`<${Block} key="empty" html=${emptyHtml} />`;
  // The main line keeps what needs you, decisions and results; the rest is drawn and shown with L.
  const main = !buddyOnly && !bookmarkedOnly;
  const quiet = main ? quietRows(blocks.filter(b => b.kind === 'topic'), task) : new Set();
  // your own setting changes are no news to you; a merge stays
  const own = b => main && b.kind === 'evt' && /^<b>human<\/b> set (?!.*(merge|<b>))/.test(b.model.labelHtml);
  const draw = b => {
    const C = KINDS[b.kind];
    const row = C ? h(C, { key: b.key, model: b.model, ctx, ...(b.kind === 'topic' ? { marks, context: !!bookmarkedOnly } : null) }) : h(Block, { key: b.key, html: b.html });
    return quiet.has(b) || own(b) ? h('div', { key: b.key, class: 'stream-quiet' }, row) : row;
  };
  return h('div', { class: 'stream story', key: taskId }, buddyOnly || bookmarkedOnly ? blocks.map(draw)
    // Old Planner conversations are not folded on the main line but hidden, like the rest of its activity.
    : withHistory(blocks, b => b.kind === 'topic' && b.model, advances, draw, count,
      main ? b => b.model.block.kind === 'story' && !isMarked(b.model) : null));
}
