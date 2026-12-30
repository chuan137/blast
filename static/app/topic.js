import { useState } from 'preact/hooks';
import { html } from './html.js';
import { RunProgress, Message, runTools } from './blocks.js';
import { speakerModel, renderLead, fmtClock, itemsOf, isDirector, isDirectorItem } from './lib/index.js';
import { OutputForm } from './item-io.js';
import { StoryBlock } from './story.js';
import { BuddyTurn } from './buddy-workspace.js';
import { bookmarkTools, turnIdOf, answerIdOf } from './bookmarks.js';
import { expand } from './store.js';

function Request({ model: m, ctx, tools }) {
  const source = m.source || {};
  const author = m.turn || source.author === 'You' ? 'human' : source.author || 'agent';
  const prompt = (m.turn?.question || m.prompt || '').trim();
  const first = prompt.split('\n', 1)[0].trim();
  const preview = first.length > 64 ? first.slice(0, 63) + '…' : first;
  const decision = !!m.isDecision;
  const lines = prompt.split('\n').length;
  const long = lines > 10 || prompt.length > 600;
  const [collapsed, setCollapsed] = useState(true);
  const [expanded, setExpanded] = useState(false);
  if (!prompt) return null;
  if (decision) {
    const folded = long && collapsed;   // a short one has no button, so it stays open
    const model = {
      tools, speaker: speakerModel({ author, via: source.via }), cls: 'is-activity is-decision',
      time: m.meta, eid: m.eid, anchors: m.anchors, badge: { label: '决策', cls: 'is-decision' },
      attrs: { 'data-decision': '1' },
      title: folded ? { text: preview } : null,
      bodyHtml: folded ? null : renderLead(prompt),
      children: long ? html`<button class="request-text" type="button" data-act="request-text"
        aria-expanded=${!folded} onClick=${() => setCollapsed(!collapsed)}>${folded ? '展开' : '收起'}</button>` : null,
    };
    return html`<${Message} model=${model} ctx=${ctx} />`;
  }
  const model = {
    tools, speaker: speakerModel({ author, via: source.via }), cls: 'is-activity',
    time: m.turn ? fmtClock(m.turn.ts) : m.meta,
    eid: m.turn ? 'request:buddy:' + m.key : m.eid, anchors: m.anchors,
    title: expanded ? null : { text: preview },
    bodyHtml: expanded ? renderLead(prompt) : null,
    children: preview !== prompt ? html`<button class="request-text" type="button" data-act="request-text"
      aria-expanded=${expanded} onClick=${() => setExpanded(!expanded)}>${expanded ? '收起' : '查看原文'}</button>` : null,
  };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

function Activity({ model: m, ctx, tools }) {
  const decision = m.activity === 'decision';
  const title = decision ? (m.hasDecision ? m.title : m.running ? '运行中' : m.tag || m.stateTip) : m.note;
  const decisions = m.decisions;   // a string, maybe empty, for the Planner; null otherwise
  const full = m.details || m.bodyHtml;
  const details = decisions == null ? full : null;
  const record = {
    speaker: speakerModel({ author: m.role }), time: m.meta, eid: m.eid, anchors: m.anchors,
    cls: 'is-activity', kind: m.eventLabel ? { label: m.eventLabel } : null,
    title: title ? { text: title, html: m.titleHtml || null } : null,
    stats: m.stats, isNew: m.isNew,
    tools: runTools({ promptRef: m.acts?.prompt, sessionCmd: m.acts?.session, extra: tools }, ctx),
    body: html`${m.progress ? html`<${RunProgress} ...${m.progress} />` : null}${m.question ? html`<div class="planner-question"><${StoryBlock} model=${m.question} ctx=${ctx} inline /></div>` : null}
      ${decisions ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${{ __html: decisions }}></div>` : null}
      ${decisions != null && full ? html`<div class="msg-text is-full stream-quiet" dangerouslySetInnerHTML=${{ __html: full }}></div>` : null}
      ${details ? html`<details class="plan-details"><summary>详情</summary>
        <div class="msg-text is-full" dangerouslySetInnerHTML=${{ __html: details }}></div></details>` : null}
      ${m.bodyFields?.length ? html`<${OutputForm} mode="compact" rows=${m.bodyFields} ctx=${ctx} />` : null}`,
    // a planner card has no footer: its refs, files and diff live in the item cards, not here
  };
  return html`<${Message} model=${record} ctx=${ctx} />`;
}

// What the main line leaves out: an answered question (its answer row stays), and a director planning round
// without substance (no decisions, question or bodyFields), planned, running or done. It stays when it is
// blocked or needs you, carries a message to the Planner, or replies to your own message with some text.
export function quietRows(blocks, task) {
  const asked = new Set(blocks.filter(({ model }) => {
    const m = model.block.model;
    return m.activity === 'request' && !m.isDecision && m.source?.author === 'You';
  }).map(({ model }) => model.block.model.key));
  const items = new Map(itemsOf(task || {}).map(it => [it.key, it]));
  return new Set(blocks.filter(({ model: { block } }) => {
    const m = block.model;
    if (block.kind !== 'story') return false;
    if (m.activity === 'ask') return !m.question;
    const it = items.get(m.key);
    // a planning round is what the board model says it is; a row whose item is not on the board goes by its role
    const planning = it ? isDirectorItem(it, task) : isDirector(m.role, task);
    if (!planning || m.question || m.decisions || m.bodyFields?.length) return false;
    if (m.st === 'blocked' || m.st === 'you' || (m.activity === 'note' && m.eventLabel === '受阻')) return false;
    if (m.activity === 'request' && m.prompt) return false;
    // a reply to you that is still queued or running has nothing to read yet: the status bar covers it
    return !asked.has(m.key) || ((m.st === 'planned' || m.st === 'running') && !m.bodyHtml);
  }));
}

// marks: { has(turn), set(turn, on) }; context: show the way back to the thread (the bookmark view)
export function Topic({ model: { block, topic }, ctx, about, marks, context }) {
  const m = block.model;
  const isBuddy = block.kind === 'buddy';
  const turn = marks ? turnIdOf(block) : '';
  const marked = !!turn && marks.has(turn);
  const answer = marks && answerIdOf(block);
  const saved = !!answer && marks.has(answer);
  const answerOnly = context && saved && !marked;
  const open = t => ctx.openItem && ctx.openItem(topic.anchorItem || (isBuddy ? '' : m.key), { turn: t, anchor: topic.anchorItem || '' });
  const tools = !answerOnly && turn && marks.lead.has(block.key)
    ? bookmarkTools({ turn, marked, onMark: marks.set, context, onContext: open }) : null;
  const answerTools = answer ? bookmarkTools({ turn: answer, marked: saved, onMark: marks.set, context: context && saved, onContext: open }) : null;
  return html`<div class=${'activity-entry' + (marked ? ' is-bookmarked' : '')} data-topic=${topic.id} data-about=${about} data-turn=${turn || null}>
    ${!answerOnly && (isBuddy || m.activity === 'request') ? html`<${Request} tools=${tools} model=${m} ctx=${ctx} />` : null}
    ${isBuddy ? html`<${BuddyTurn} answerId=${answer} tools=${answerTools} model=${m} ctx=${ctx} />`
      : m.activity !== 'request' ? html`<${Activity} tools=${tools} model=${m} ctx=${ctx} />` : null}
  </div>`;
}

// Evaluate progress within the visible timeline. A conversation id can span many
// requests, so a newer turn in the same conversation must stay independent.
// hide(row): an old conversation this returns true for is left out of the fold, drawn quiet (shown with L).
export function withHistory(rows, topicOf, advances, draw, marked, hide) {
  const cutoff = rows.findLastIndex(advances);
  if (cutoff < 1) return rows.map(draw);
  // Keep the initiating request visible when its Planner decision comes after the card.
  const recent = new Set();
  for (const row of rows.slice(cutoff)) {
    const t = topicOf(row);
    if (t && t.block.kind === 'story') recent.add(t.block.model.key);
  }
  const result = [];
  let group = [];
  let position;
  const flush = () => {
    if (!group.length) return;
    const names = new Set(group.map(row => topicOf(row).block.kind === 'buddy' ? 'Buddy' : 'Planner'));
    const key = 'history:' + topicOf(group[0]).block.key;
    const count = marked ? marked(group.map(topicOf)) : 0;
    result.splice(position, 0, html`<details class="topic-history" key=${key} data-fold=${count ? key : null} open=${expand.get(key) === true}
      onToggle=${e => { if (e.currentTarget.open !== (expand.peek(key) === true)) expand.set(key, e.currentTarget.open); }}>
      <summary>之前的对话 <span>${[...names].join(' · ')}</span>
        ${count ? html`<span class="topic-history-marks" data-bookmark-count title="本组收藏">${count}</span>` : null}</summary>
      ${group.map(draw)}
    </details>`);
    group = [];
  };
  rows.forEach((row, i) => {
    const t = topicOf(row);
    // One fold between cards. Pending topics stay visible without splitting the fold.
    if (advances(row)) flush();
    // A decision stays where the board put it: earlier plain history folds before it, later history folds apart.
    if (t?.pinned) { flush(); result.push(draw(row)); }
    else if (i < cutoff && t?.settled && !recent.has(t.block.model.key)) {
      if (hide?.(row)) result.push(html`<div class="stream-quiet" key=${'quiet:' + t.block.key}>${draw(row)}</div>`);
      else {
        if (!group.length) position = result.length;
        group.push(row);
      }
    } else result.push(draw(row));
  });
  flush();
  return result;
}
