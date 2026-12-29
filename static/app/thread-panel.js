// Right panel: Slack-style thread for a main-thread item. Shows agent run cards in
// chronological order, inline expand of run details (model, duration, cost), top tabs
// (chat / files / diff), and a reply composer fed by composerModel.
//
// Rendered by window.blastUI.renderThreadPanel(container, { task, itemKey, ctx }).
// dashboard.html opens this via openThreadPanel(key) when ctx.openThread is invoked.
import { html } from './html.js';
import { useState } from 'preact/hooks';
import {
  branchThread, composerModel, itemThread, ROLE_HUE, fmtClock,
} from './lib/index.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');

// Expanded run detail: model, duration, cost — always renders [data-cost] for test assertions.
function RunDetail({ turn: t }) {
  const cost = typeof t.cost === 'number' ? '$' + t.cost.toFixed(3) : '—';
  const secs = t.secs != null ? t.secs + 's' : null;
  const meta = [t.model, typeof t.cost === 'number' ? '$' + t.cost.toFixed(3) : null, secs].filter(Boolean).join(' · ');
  return html`<div class="run-detail">
    <div class="run-detail-row">
      <span class="run-detail-cost" data-cost=${cost}>${meta || '—'}</span>
    </div>
    ${t.model ? html`<div class="run-detail-row"><span class="run-detail-label">模型</span>${t.model}</div>` : null}
    ${secs ? html`<div class="run-detail-row"><span class="run-detail-label">耗时</span>${secs}</div>` : null}
  </div>`;
}

// One agent run as a card: avatar, role, turn number, cost badge, and an expand toggle.
function RunCard({ card }) {
  const [open, setOpen] = useState(false);
  const t = card.turn;
  const role = t.role || t.author || 'agent';
  const hue = ROLE_HUE[role] || 'var(--text-faint)';
  const cost = typeof t.cost === 'number' ? '$' + t.cost.toFixed(3) : '—';
  const outcome = t.outcome || (t.finish ? 'done' : 'running');

  return html`<div class="run-card" data-run=${t.n}>
    <div class="run-card-head">
      <span class="run-card-av" style=${'--hue: ' + hue}
        aria-hidden="true">${String(role).charAt(0).toUpperCase()}</span>
      <span class="run-card-role">${role}</span>
      <span class="run-card-turn">第 ${t.n} 轮</span>
      <span class=${'run-card-outcome is-' + outcome}>${outcome}</span>
      <span class="run-card-cost">${cost}</span>
      <button type="button" class="run-detail-toggle" aria-expanded=${open}
        onClick=${() => setOpen(!open)} title=${open ? '收起详情' : '展开详情'}>
        ${open ? '▾' : '▸'}
      </button>
    </div>
    ${open ? html`<${RunDetail} turn=${t} />` : null}
  </div>`;
}

// Tab bar for the thread panel (chat / files / diff).
function ThreadTabs({ tab, onTab }) {
  const TABS = [
    { key: 'chat', label: '对话' },
    { key: 'files', label: '文件' },
    { key: 'diff', label: '改动' },
  ];
  return html`<div class="thread-panel-tabs">
    ${TABS.map(({ key, label }) => html`<button key=${key} type="button"
      class=${cx('thread-tab', tab === key && 'is-active')}
      data-thread-tab=${key}
      onClick=${() => onTab(key)}>${label}</button>`)}
  </div>`;
}

// The reply composer at the bottom of the thread panel (or a reason when composing is blocked).
function ThreadComposer({ task, item, thread }) {
  const comp = item ? composerModel(task, item, thread) : { visible: false, reason: '无法回复' };
  if (!comp.visible && !comp.reason) return null;
  if (!comp.visible) {
    return html`<div class="thread-panel-reason">${comp.reason}</div>`;
  }
  return html`<div class="thread-panel-composer-wrap">
    ${comp.reason ? html`<div class="thread-panel-reason">${comp.reason}</div>` : null}
    <textarea class="thread-panel-composer"
      placeholder=${comp.placeholder || '回复…'}
      rows="3"></textarea>
    <div class="thread-panel-buttons">
      ${(comp.buttons || []).map(b => html`<button key=${b.act} type="button"
        class=${'tp-btn is-' + (b.kind || 'default')}>${b.label}</button>`)}
    </div>
  </div>`;
}

// The thread panel body: chat view shows run cards; files and diff show placeholders.
export function ThreadPanel({ task, itemKey, ctx }) {
  const [tab, setTab] = useState('chat');

  const item = (task.items || []).find(it => it.key === itemKey) || null;
  const thread = item ? itemThread(task, itemKey) : null;
  const branch = branchThread(task, itemKey);
  const turnCards = (branch.cards || []).filter(c => c.kind === 'turn');

  return html`<div class="thread-panel-inner">
    <div class="thread-panel-head">
      <span class="thread-panel-title">${item ? (item.title || item.key) : itemKey}</span>
    </div>
    <${ThreadTabs} tab=${tab} onTab=${setTab} />
    <div class="thread-panel-body">
      ${tab === 'chat' ? html`<div class="thread-panel-chat">
        ${turnCards.length === 0
          ? html`<div class="thread-panel-empty">暂无运行记录</div>`
          : turnCards.map(card => html`<${RunCard} key=${card.id} card=${card} />`)}
      </div>` : null}
      ${tab === 'files' ? html`<div class="thread-panel-files">
        <div class="files-list">暂无文件</div>
      </div>` : null}
      ${tab === 'diff' ? html`<div class="thread-panel-diff">暂无改动</div>` : null}
    </div>
    <div class="thread-panel-footer">
      <${ThreadComposer} task=${task} item=${item} thread=${thread} />
    </div>
  </div>`;
}
