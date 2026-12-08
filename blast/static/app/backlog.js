// Backlog view: six columns of task cards. Props: { tasks, onConfig(task, change) -> Promise, onOpen(task) }.
// Idea/design/ready accept a drop (a tag change); running/waiting/done only show state.
import { useState } from 'preact/hooks';
import { html } from './html.js';
import { BACKLOG_COLUMNS, groupBacklog, backlogCard, canDropOn, moveChange, startChange } from './lib/backlog.js';

const usd = (n) => '$' + (Math.round(n * 100) / 100).toString();

function Card({ task, onStart, onOpen, onDragStart }) {
  const c = backlogCard(task);
  return html`
    <div class=${'bl-card' + (c.failed ? ' is-failed' : '')} data-task=${c.id} draggable="true" role="button" tabIndex="0"
         onClick=${() => onOpen(task)} onDragStart=${(e) => onDragStart(e, task)}
         onKeyDown=${(e) => { if (e.key === 'Enter') onOpen(task); }}>
      <div class="bl-title">${c.number ? html`<span class="bl-num">t${c.number}</span> ` : null}${c.title}</div>
      ${c.goal ? html`<div class="bl-goal">${c.goal}</div>` : null}
      ${c.blockedBy.length ? html`<div class="bl-blocks">${c.blockedBy.map((b) => html`<span key=${b} class="link-chip link-blocks is-held">blocked by ${b}</span>`)}</div>` : null}
      <div class="bl-foot">
        <span class="bl-cost">${usd(c.spent)}${c.cap != null ? ' / ' + usd(Number(c.cap)) : ''}</span>${' '}
        ${c.startable ? html`<button type="button" class="bl-start" data-act="start"
            onClick=${(e) => { e.stopPropagation(); onStart(task); }}>Start</button>` : null}
      </div>
      ${c.lastReport ? html`<div class="bl-report">${c.lastReport}</div>` : null}
    </div>`;
}

export function Backlog({ tasks, onConfig, onOpen }) {
  const [error, setError] = useState('');
  const [over, setOver] = useState('');
  const groups = groupBacklog(tasks);
  const byId = {};
  tasks.forEach((t) => { byId[t.id] = t; });
  const send = (task, change) => {
    if (!change) return;
    setError('');
    Promise.resolve(onConfig(task, change)).catch((err) => setError((err && err.message) || String(err)));
  };
  const onDragStart = (e, task) => {
    if (e.dataTransfer) { e.dataTransfer.effectAllowed = 'move'; e.dataTransfer.setData('text/plain', task.id); }
  };
  return html`
    <div class="bl">
      ${error ? html`<div class="bl-error" data-error role="alert">${error}</div>` : null}
      ${tasks.length ? null : html`<div class="bl-empty" data-empty>No tasks yet</div>`}
      <div class="bl-cols">
        ${BACKLOG_COLUMNS.map((col) => html`
          <section key=${col.key} class=${'bl-col' + (over === col.key ? ' is-over' : '')} data-col=${col.key}
              onDragOver=${(e) => { if (canDropOn(col.key)) { e.preventDefault(); setOver(col.key); } }}
              onDragLeave=${() => setOver('')}
              onDrop=${(e) => {
                setOver('');
                if (!canDropOn(col.key)) return;
                e.preventDefault();
                const task = byId[e.dataTransfer && e.dataTransfer.getData('text/plain')];
                if (task) send(task, moveChange(task, col.key));
              }}>
            <header class="bl-head"><span>${col.title}</span><span class="bl-count" data-count>${groups[col.key].length}</span></header>
            ${groups[col.key].map((t) => html`<${Card} key=${t.id} task=${t} onOpen=${onOpen} onDragStart=${onDragStart}
                onStart=${(x) => send(x, startChange(x))} />`)}
          </section>`)}
      </div>
    </div>`;
}
