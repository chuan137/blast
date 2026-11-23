// The thread: blocks under one `.stream`. Switching task starts a fresh stream.
// blocks: [{ key, kind, model }] drawn by a component, or [{ key, html }] still drawn from markup.
import { h } from 'preact';
import { html } from './html.js';
import { Block } from './html-bridge.js';
import { DaySep, Message, EventRow } from './blocks.js';
import { StoryBlock, AgentCard } from './story.js';
import { NeedsYou } from './right-timeline.js';
import { useState } from 'preact/hooks';

// "Needs you": the items waiting on a person, each a link to its thread. model: lib/thread.js needsYouModel
function NeedsBlock({ model, ctx }) {
  return html`<div class="needs-wrap"><${NeedsYou} needs=${model} onOpen=${ctx.openItem} /></div>`;
}

// The Director bar at the thread's end: who takes over when the task idles, and Auto Start / Pause / Resume.
// model: { run, director, hasDirector }; ctx.configTask(change) -> Promise
function PlannerBox({ model: m, ctx }) {
  const [role, setRole] = useState(m.director || 'planner');
  const act = (change) => () => Promise.resolve(ctx.configTask(change)).catch(() => {});
  const auto = m.run === 'running' && m.hasDirector;
  let body;
  if (m.run === 'closed') {
    body = html`<span class="planner-box-s">Closed · ${m.outcome}</span><span class="cmp-gap"></span>
      <button type="button" data-act="resume" class="cmp-btn is-primary" onClick=${act({ state: 'resume' })}>Resume</button>`;
  } else if (m.run === 'paused') {
    body = html`<span class="planner-box-s">Paused</span><span class="cmp-gap"></span>
      <button type="button" data-act="resume" class="cmp-btn is-primary" onClick=${act({ state: 'resume' })}>Resume</button>`;
  } else if (auto) {
    body = html`<span class="planner-box-s">Auto · ${m.director || 'planner'} active</span><span class="cmp-gap"></span>
      <button type="button" data-act="pause" class="cmp-btn" onClick=${act({ state: 'pause' })}>Pause</button>`;
  } else {
    body = html`<span class="planner-box-s">No planner · escalates directly to you</span><span class="cmp-gap"></span>
      <select class="planner-box-role" data-act="director" value=${role} onChange=${(e) => setRole(e.target.value)}>
        <option value="planner">planner</option><option value="chair">chair</option></select>
      <button type="button" data-act="auto-start" class="cmp-btn is-primary" onClick=${act({ state: 'start', director: role })}>Auto Start</button>
      ${m.run === 'running' ? html`<button type="button" data-act="pause" class="cmp-btn" onClick=${act({ state: 'pause' })}>Pause</button>` : null}`;
  }
  return html`<div class="planner-box"><div class="planner-box-l">Director</div><div class="planner-box-bar">${body}</div></div>`;
}

const KINDS = { sep: DaySep, msg: Message, evt: EventRow, story: StoryBlock, card: AgentCard,
  needs: NeedsBlock, planner: PlannerBox };

export function Stream({ blocks, taskId, emptyHtml, ctx }) {
  if (!blocks.length) return html`<${Block} key="empty" html=${emptyHtml} />`;
  return h('div', { class: 'stream', key: taskId }, blocks.map((b) => {
    const C = KINDS[b.kind];
    return C ? h(C, { key: b.key, model: b.model, ctx }) : h(Block, { key: b.key, html: b.html });
  }));
}
