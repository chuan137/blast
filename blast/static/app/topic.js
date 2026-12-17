import { useState } from 'preact/hooks';
import { html } from './html.js';
import { Message, runTools } from './blocks.js';
import { speakerModel, renderLead, fmtClock } from './lib/index.js';
import { CardAttachments, OutputForm } from './item-io.js';
import { StoryBlock, DiffPill } from './story.js';
import { BuddyTurn } from './buddy-workspace.js';

function Request({ model: m, ctx }) {
  const source = m.source || {};
  const author = m.turn || source.author === 'You' ? 'human' : source.author || 'agent';
  const prompt = (m.turn?.question || m.prompt || '').trim();
  const first = prompt.split('\n', 1)[0].trim();
  const preview = first.length > 64 ? first.slice(0, 63) + '…' : first;
  const [expanded, setExpanded] = useState(false);
  if (!prompt) return null;
  const model = {
    speaker: speakerModel({ author, via: source.via }), cls: 'is-activity',
    time: m.turn ? fmtClock(m.turn.ts) : m.meta,
    eid: m.turn ? 'request:buddy:' + m.key : m.eid, anchors: m.anchors,
    title: expanded ? null : { text: preview },
    bodyHtml: expanded ? renderLead(prompt) : null,
    children: preview !== prompt ? html`<button class="request-text" type="button" data-act="request-text"
      aria-expanded=${expanded} onClick=${() => setExpanded(!expanded)}>${expanded ? '收起' : '查看原文'}</button>` : null,
  };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

function Activity({ model: m, ctx }) {
  const decision = m.activity === 'decision';
  const title = decision ? (m.hasDecision ? m.title : m.running ? 'working…' : m.tag || m.stateTip) : m.note;
  const details = m.details || m.bodyHtml;
  const record = {
    speaker: speakerModel({ author: m.role }), time: m.meta, eid: m.eid, anchors: m.anchors,
    cls: 'is-activity', kind: m.eventLabel ? { label: m.eventLabel } : null,
    title: title ? { text: title, html: m.titleHtml || null } : null,
    stats: m.stats, isNew: m.isNew,
    tools: m.acts && runTools({ promptRef: m.acts.prompt, sessionCmd: m.acts.session }, ctx),
    body: html`${m.question ? html`<div class="planner-question"><${StoryBlock} model=${m.question} ctx=${ctx} inline /></div>` : null}
      ${details ? html`<details class="plan-details"><summary>详情</summary>
        <div class="msg-text is-full" dangerouslySetInnerHTML=${{ __html: details }}></div></details>` : null}
      ${m.bodyFields?.length ? html`<${OutputForm} mode="compact" rows=${m.bodyFields} ctx=${ctx} />` : null}`,
    attach: decision && html`<${CardAttachments} compact rows=${m.fields} bodyFields=${m.bodyFields}
      refs=${m.outputRefs} files=${m.files} ctx=${ctx}
      diff=${m.diff && html`<${DiffPill} diff=${m.diff} onOpen=${ctx.openDiff} />`} />`,
  };
  return html`<${Message} model=${record} ctx=${ctx} />`;
}

export function Topic({ model: { block, topic }, ctx, about }) {
  const m = block.model;
  const isBuddy = block.kind === 'buddy';
  return html`<div class="activity-entry" data-topic=${topic.id} data-about=${about}>
    ${isBuddy || m.activity === 'request' ? html`<${Request} model=${m} ctx=${ctx} />` : null}
    ${isBuddy ? html`<${BuddyTurn} model=${m} ctx=${ctx} />`
      : m.activity !== 'request' ? html`<${Activity} model=${m} ctx=${ctx} />` : null}
  </div>`;
}

// Evaluate progress within the visible timeline. A conversation id can span many
// requests, so a newer turn in the same conversation must stay independent.
export function withHistory(rows, topicOf, advances, draw) {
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
    result.splice(position, 0, html`<details class="topic-history" key=${key}>
      <summary>之前的对话 <span>${[...names].join(' · ')}</span></summary>
      ${group.map(draw)}
    </details>`);
    group = [];
  };
  rows.forEach((row, i) => {
    const t = topicOf(row);
    // One fold between cards. Pending topics stay visible without splitting the fold.
    if (advances(row)) flush();
    if (i < cutoff && t?.settled && !recent.has(t.block.model.key)) {
      if (!group.length) position = result.length;
      group.push(row);
    } else result.push(draw(row));
  });
  flush();
  return result;
}
