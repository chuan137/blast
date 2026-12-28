// Inbox shows active work, items that need attention, and recent completions. Plan / Design uses the same
// task model for the Idea, Design, and Ready columns.
import { useState } from 'preact/hooks';
import { html } from './html.js';
import { BACKLOG_COLUMNS, groupBacklog, tagFilterTasks, backlogCard, canDropOn, moveChange, startChange,
  nowCard, attentionReason, recentDone, doneCard } from './lib/backlog.js';
import { relTime } from './lib/format.js';
import { INBOX_KINDS, inboxRows, sortInbox } from './lib/inbox.js';
import { taskLastActivity } from './lib/board.js';
import { InboxRow } from './inbox.js';

const usd = (n) => '$' + (Math.round(n * 100) / 100).toString();
const RECENT = 6;
const OUTCOME = {
  RESOLVED: { mark: '✓', cls: 'is-ok', label: 'Resolved' },
  ABANDONED: { mark: '–', cls: 'is-muted', label: 'Abandoned' },
  BUDGET_LIMITED: { mark: '$', cls: 'is-warn', label: 'Budget limited' },
};

// Spend, only once there is some; over the cap reads amber
function Cost({ c, cap = true }) {
  if (!c.spent) return null;
  return html`<span class=${'bl-cost' + (c.over ? ' is-over' : '')} title=${c.over ? 'Over budget' : ''}>${usd(c.spent)}${cap && c.cap != null ? ' / ' + usd(Number(c.cap)) : ''}</span>`;
}

const Num = ({ c }) => (c.number ? html`<span class="bl-num">t${c.number}</span> ` : null);
const Since = ({ ts, prefix = '' }) => (ts ? html`<span class="bl-since" data-since=${ts} data-prefix=${prefix}>${prefix}${relTime(ts)}</span>` : null);

const open = (task, onOpen) => ({
  role: 'button', tabIndex: 0, 'data-task': task.id,
  onClick: () => onOpen(task),
  onKeyDown: (e) => { if (e.key === 'Enter') onOpen(task); },
});

function NowCard({ task, onOpen }) {
  const c = nowCard(task);
  const pct = c.total ? Math.round((c.done / c.total) * 100) : 0;
  return html`
    <div class="bl-now-card" ...${open(task, onOpen)}>
      <span class="bl-role" style=${'--hue: ' + c.hue} aria-hidden="true">${(c.role || '?').charAt(0).toUpperCase()}<i class="bl-pulse"></i></span>
      <div class="bl-now-main">
        <div class="bl-now-title"><${Num} c=${c} />${c.title}</div>
        ${c.step ? html`<div class="bl-now-step"><span class="bl-now-who">${c.role}</span>${c.step}</div>` : null}
        ${c.total ? html`<div class="bl-progress"><span class="bl-bar"><i style=${'width: ' + pct + '%'}></i></span><span>${c.done} of ${c.total} items</span></div>` : null}
      </div>
      <div class="bl-now-meta"><${Since} ts=${c.since} prefix="started " /><${Cost} c=${c} /></div>
    </div>`;
}

function AttentionRow({ task, reason, onOpen }) {
  const c = backlogCard(task);
  const r = reason || { kind: 'blocked', label: 'Waiting', detail: '' };
  return html`
    <div class=${'bl-row bl-attn-row is-' + r.kind} ...${open(task, onOpen)}>
      <span class="bl-reason">${r.label}</span>
      <span class="bl-row-title"><${Num} c=${c} />${c.title}</span>
      <span class="bl-row-detail">${c.blockedBy.map((b) => html`<span key=${b} class="link-chip link-blocks is-held">after ${b}</span> `)}${r.detail || c.lastReport}</span>
      <${Cost} c=${c} />
    </div>`;
}

function DoneRow({ task, onOpen }) {
  const c = doneCard(task);
  const o = OUTCOME[c.outcome] || OUTCOME.RESOLVED;
  return html`
    <div class="bl-row bl-done-row" ...${open(task, onOpen)}>
      <span class=${'bl-outcome ' + o.cls} title=${o.label}>${o.mark}</span>
      <span class="bl-row-title"><${Num} c=${c} />${c.title}</span>
      <span class="bl-row-detail">${c.lastReport}</span>
      <${Since} ts=${c.at} />
      <${Cost} c=${c} cap=${false} />
    </div>`;
}

function Card({ task, onStart, onOpen, onDragStart }) {
  const c = backlogCard(task);
  return html`
    <div class=${'bl-card' + (c.failed ? ' is-failed' : '')} draggable="true" ...${open(task, onOpen)}
         onDragStart=${(e) => onDragStart(e, task)}>
      <div class="bl-title"><${Num} c=${c} />${c.title}</div>
      ${c.goal ? html`<div class="bl-goal">${c.goal}</div>` : null}
      ${c.blockedBy.length ? html`<div class="bl-blocks">${c.blockedBy.map((b) => html`<span key=${b} class="link-chip link-blocks is-held">after ${b}</span>`)}</div>` : null}
      ${c.lastReport ? html`<div class="bl-report">${c.lastReport}</div>` : null}
      ${c.spent || c.startable ? html`<div class="bl-foot"><${Cost} c=${c} />${' '}
        ${c.startable ? html`<button type="button" class="bl-start" data-act="start"
            onClick=${(e) => { e.stopPropagation(); onStart(task); }}>Start</button>` : null}</div>` : null}
    </div>`;
}

const Head = ({ title, n, children }) => html`
  <header class="bl-sec-head"><h2>${title}</h2><span class="bl-count" data-count>${n}</span><span class="bl-sec-tools">${children}</span></header>`;

export function Backlog({ tasks, onConfig, onOpen, phone = false, inbox = null, page }) {
  const [error, setError] = useState('');
  const [over, setOver] = useState('');
  const [doneLimit, setDoneLimit] = useState(RECENT);
  const groups = groupBacklog(tasks);
  const pinned = page === 'planning' ? [] : tagFilterTasks(tasks, 'pinned');
  const done = recentDone(groups.done);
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
  const plan = BACKLOG_COLUMNS.filter((c) => canDropOn(c.key));
  if (phone) plan.reverse();
  // An active run can need a decision even while its task stays in Now.
  const asks = inbox ? tasks.flatMap(t => groups.waiting.includes(t)
    ? inboxRows(t) : inboxRows(t).filter(r => r.kind === 'policy')) : [];
  const asked = new Set(asks.map((r) => r.taskId));
  const attn = groups.waiting.filter((t) => !asked.has(t.id));
  const waiting = sortInbox([...asks, ...attn.map((task) => ({ task, activityAt: taskLastActivity(task) }))]);
  const needs = waiting.length;
  const at = (inbox && inbox.now) || Date.now() / 1000;
  return html`
    <div class="bl">
      ${error ? html`<div class="bl-error" data-error role="alert">${error}</div>` : null}
      ${tasks.length ? null : html`<div class="bl-empty" data-empty>No tasks yet</div>`}

      ${pinned.length ? html`<section class="bl-sec" data-col="pinned">
        <${Head} title="Pinned" n=${pinned.length} />
        <div class="bl-list">
          ${pinned.map((t) => html`
            <div key=${t.id} class="bl-row" ...${open(t, onOpen)}>
              <span class="bl-row-title"><${Num} c=${t} />${t.title}</span>
            </div>`)}
        </div>
      </section>` : null}

      ${page !== 'planning' ? html`<section class="bl-sec bl-now" data-col="running">
        <${Head} title="Now" n=${groups.running.length} />
        ${groups.running.length
          ? groups.running.map((t) => html`<div key=${t.id}>
              <${NowCard} task=${t} onOpen=${onOpen} />
              ${inbox ? inboxRows(t).filter(r => r.kind !== 'policy').map((r) => html`<${InboxRow} key=${r.key} r=${r} at=${at} onOpen=${inbox.onOpen} ctx=${inbox.ctx} />`) : null}
            </div>`)
          : html`<div class="bl-quiet">Nothing running</div>`}
      </section>

      <section class=${'bl-sec bl-attn' + (needs ? ' has-items' : '')} data-col="waiting">
        <${Head} title="Needs you" n=${needs} />
        ${needs
          ? html`<div class=${'bl-list' + (asks.length ? ' bl-needs' : '')}>
              ${waiting.map((r) => {
                if (r.kind && r.kind !== 'merge') return html`<${InboxRow} key=${r.key} r=${r} at=${at} onOpen=${inbox.onOpen} ctx=${inbox.ctx} />`;
                const task = r.taskId ? byId[r.taskId] : r.task;
                const reason = r.kind ? { kind: r.kind, label: INBOX_KINDS[r.kind].label, detail: r.note } : attentionReason(task);
                return html`<${AttentionRow} key=${r.key || task.id} task=${task} reason=${reason} onOpen=${r.kind ? () => inbox.onOpen(r) : onOpen} />`;
              })}</div>`
          : html`<div class="bl-quiet is-ok">✓ Nothing blocked, nothing waiting on you</div>`}
      </section>

      <section class="bl-sec bl-recent" data-col="done">
        <${Head} title="Just finished" n=${done.length} />
        ${done.length
          ? html`<div class="bl-list">${done.slice(0, doneLimit).map((t) => html`<${DoneRow} key=${t.id} task=${t} onOpen=${onOpen} />`)}</div>`
          : html`<div class="bl-quiet">Nothing finished yet</div>`}
        ${doneLimit < done.length ? html`<button type="button" class="text-btn bl-more" onClick=${() => setDoneLimit(n => n + RECENT)}>Load more</button>` : null}
      </section>` : null}

      ${page !== 'inbox' ? html`<section class="bl-sec bl-plan">
        ${page || phone ? null : html`<header class="bl-sec-head"><h2>Planning</h2><span class="bl-sec-tools bl-hint">Drag a card to change its stage</span></header>`}
        <div class="bl-cols">
          ${plan.map((col) => html`
            <section key=${col.key} class=${'bl-col' + (over === col.key ? ' is-over' : '')} data-col=${col.key}
                onDragOver=${(e) => { e.preventDefault(); setOver(col.key); }}
                onDragLeave=${() => setOver('')}
                onDrop=${(e) => {
                  setOver('');
                  e.preventDefault();
                  const task = byId[e.dataTransfer && e.dataTransfer.getData('text/plain')];
                  if (task) send(task, moveChange(task, col.key));
                }}>
              <header class="bl-head"><span>${col.title}</span><span class="bl-count" data-count>${groups[col.key].length}</span></header>
              ${groups[col.key].map((t) => html`<${Card} key=${t.id} task=${t} onOpen=${onOpen} onDragStart=${onDragStart}
                  onStart=${(x) => send(x, startChange(x))} />`)}
            </section>`)}
        </div>
      </section>` : null}
    </div>`;
}
