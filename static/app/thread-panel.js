// Right panel: Slack-style thread for a main-thread item. Shows agent run cards and
// user replies in chronological order, inline expand of run details (model, duration,
// inputContext, outputContext, cost), top tabs (chat / files N / diff N), and a reply
// composer fed by composerModel.
//
// Rendered by window.blastUI.renderThreadPanel(container, { task, itemKey, ctx }).
// dashboard.html opens this via openThreadPanel(key) when ctx.openThread is invoked.
import { html } from './html.js';
import { useState } from 'preact/hooks';
import {
  branchThread, composerModel, itemThread, threadArtifacts,
  inputContext, outputContext, ROLE_HUE, fmtClock, plural,
} from './lib/index.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');

// Expanded run detail: model, duration, inputContext entries, outputContext entries, cost.
// Always renders [data-cost] for test assertions.
function RunDetail({ task, itemKey, turn: t }) {
  const cost = typeof t.cost === 'number' ? '$' + t.cost.toFixed(3) : '—';
  const secs = t.secs != null ? t.secs + 's' : null;

  // Per-turn input / output context from lib/thread.js
  const inCtx = inputContext(task, itemKey, { turn: t.n });
  const outCtx = outputContext(task, itemKey, [], { turn: t.n });

  return html`<div class="run-detail">
    <div class="run-detail-row">
      <span class="run-detail-cost" data-cost=${cost}>${cost}</span>
    </div>
    ${t.model ? html`<div class="run-detail-row"><span class="run-detail-label">模型</span> ${t.model}</div>` : null}
    ${secs ? html`<div class="run-detail-row"><span class="run-detail-label">耗时</span> ${secs}</div>` : null}
    ${inCtx.length > 0 ? html`<div class="run-detail-section">
      <div class="run-detail-label run-detail-section-head">输入提示</div>
      ${inCtx.map((r, i) => html`<div key=${i} class="run-detail-ctx-row">
        ${r.kind === 'instruction' ? html`<span class="run-detail-instruction">${r.text}</span>` : null}
        ${r.kind === 'prompt' ? html`<a class="run-detail-ref" href=${r.path}>${r.label || r.path}</a>` : null}
        ${r.kind === 'ref' ? html`<span class="run-detail-ref">${r.path || (r.ref && r.ref.value) || ''}</span>` : null}
        ${r.kind === 'after' ? html`<span class="run-detail-after">after: ${r.label}</span>` : null}
        ${r.kind === 'field' ? html`<span class="run-detail-field">${r.name}: ${String(r.value || '')}</span>` : null}
      </div>`)}
    </div>` : null}
    ${outCtx.length > 0 ? html`<div class="run-detail-section">
      <div class="run-detail-label run-detail-section-head">输出</div>
      ${outCtx.map((r, i) => html`<div key=${i} class="run-detail-ctx-row">
        ${r.kind === 'diff' ? html`<span class="run-detail-diff">${r.files} +${r.added} −${r.deleted}</span>` : null}
        ${r.kind === 'file' ? html`<span class="run-detail-file">${r.label || r.path}</span>` : null}
        ${r.kind === 'ref' ? html`<span class="run-detail-ref">${typeof r.ref === 'object' ? r.ref.value : String(r.ref || '')}</span>` : null}
        ${r.kind === 'field' ? html`<span class="run-detail-field">${r.name}: ${String(r.value || '')}</span>` : null}
      </div>`)}
    </div>` : null}
  </div>`;
}

// One agent run as a card: avatar, role, turn number, cost badge, and an expand toggle.
function RunCard({ card, task, itemKey }) {
  const [open, setOpen] = useState(false);
  const t = card.turn;
  const role = t.role || t.author || 'agent';
  const hue = ROLE_HUE[role] || 'var(--text-faint)';
  const cost = typeof t.cost === 'number' ? '$' + t.cost.toFixed(3) : '—';
  const outcome = t.outcome || (t.report ? 'done' : t.blocked ? 'blocked' : t.finish ? 'ran' : 'running');
  // Show the REPORT summary title if the turn has one
  const summaryTitle = t.report && t.report.summary && t.report.summary.title;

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
    ${summaryTitle ? html`<div class="run-card-summary">${summaryTitle}</div>` : null}
    ${open ? html`<${RunDetail} task=${task} itemKey=${itemKey} turn=${t} />` : null}
  </div>`;
}

// A REPORT record card: shows the REPORT summary title as a compact run-card.
// Used when the REPORT entry is a loose record not associated with any agent run turn.
function ReportCard({ card }) {
  const e = card.e;
  const summary = e && e.summary;
  const title = summary && summary.title;
  const role = (e && e.author) || 'agent';
  const hue = ROLE_HUE[role] || 'var(--text-faint)';

  return html`<div class="run-card" data-run=${card.seq != null ? card.seq : 0}>
    <div class="run-card-head">
      <span class="run-card-av" style=${'--hue: ' + hue}
        aria-hidden="true">${String(role).charAt(0).toUpperCase()}</span>
      <span class="run-card-role">${role}</span>
      ${title ? html`<span class="run-card-summary">${title}</span>` : null}
    </div>
  </div>`;
}

// A user reply card: shows the reply text in-line.
function ReplyCard({ card }) {
  const r = card.r;
  const text = r.text || '';
  return html`<div class="reply-card">
    <span class="reply-card-av" aria-hidden="true">你</span>
    <div class="reply-card-body">${text || '(回复)'}</div>
  </div>`;
}

// Tab bar for the thread panel (chat / files N / diff N).
function ThreadTabs({ tab, onTab, filesCount, diffCount }) {
  const TABS = [
    { key: 'chat', label: '对话' },
    { key: 'files', label: filesCount > 0 ? `文件 ${filesCount}` : '文件' },
    { key: 'diff', label: diffCount > 0 ? `改动 ${diffCount}` : '改动' },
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

// The thread panel: chat view shows run cards + user replies in time order;
// files tab shows real artifacts from threadArtifacts; diff tab shows git files.
export function ThreadPanel({ task, itemKey, ctx }) {
  const [tab, setTab] = useState('chat');

  const item = (task.items || []).find(it => it.key === itemKey) || null;
  const thread = item ? itemThread(task, itemKey) : null;
  const branch = branchThread(task, itemKey);

  // Include agent run cards (kind='turn'), user reply cards (kind='reply'),
  // and REPORT record cards (kind='record' with action='REPORT') for loose reports.
  const cards = (branch.cards || []).filter(c =>
    c.kind === 'turn' || c.kind === 'reply' ||
    (c.kind === 'record' && c.e && c.e.action === 'REPORT')
  );

  // Real file lists from threadArtifacts and git data.
  const artifacts = item && thread ? threadArtifacts(item, thread) : [];
  const fileArts = artifacts.filter(a => !a.diff);
  const gitFiles = (item && item.git && item.git.files) || [];
  const filesCount = fileArts.length;
  const diffCount = gitFiles.length;

  return html`<div class="thread-panel-inner">
    <div class="thread-panel-head">
      <span class="thread-panel-title">${item ? (item.headline || item.title || item.key) : itemKey}</span>
    </div>
    <${ThreadTabs} tab=${tab} onTab=${setTab} filesCount=${filesCount} diffCount=${diffCount} />
    <div class="thread-panel-body">
      <div class="thread-panel-chat" style=${tab !== 'chat' ? 'display:none' : ''}>
        ${cards.length === 0
          ? html`<div class="thread-panel-empty">暂无运行记录</div>`
          : cards.map(card => {
              if (card.kind === 'turn') return html`<${RunCard} key=${card.id} card=${card} task=${task} itemKey=${itemKey} />`;
              if (card.kind === 'reply') return html`<${ReplyCard} key=${card.id} card=${card} />`;
              if (card.kind === 'record') return html`<${ReportCard} key=${card.id} card=${card} />`;
              return null;
            })}
      </div>
      <div class="thread-panel-files" style=${tab !== 'files' ? 'display:none' : ''}>
        ${fileArts.length === 0
          ? html`<div class="thread-panel-empty">暂无文件</div>`
          : html`<div class="files-list">
              ${fileArts.map(a => html`<div key=${a.path} class="files-list-row">
                <span class="files-list-name">${a.label || a.path.split('/').pop()}</span>
                ${a.from ? html`<span class="files-list-from">${a.from}</span>` : null}
              </div>`)}
            </div>`}
      </div>
      <div class="thread-panel-diff" style=${tab !== 'diff' ? 'display:none' : ''}>
        ${gitFiles.length === 0
          ? html`<div class="thread-panel-empty">暂无改动</div>`
          : html`<div class="files-list">
              ${gitFiles.map((f, i) => {
                const path = typeof f === 'string' ? f : (f && f.path) || '';
                const name = path ? path.split('/').pop() : path;
                const added = typeof f === 'object' && f ? f.added || 0 : 0;
                const deleted = typeof f === 'object' && f ? f.deleted || 0 : 0;
                return html`<div key=${path || i} class="files-list-row">
                  <span class="files-list-name">${name || path}</span>
                  ${added || deleted ? html`<span class="files-list-changes">+${added} −${deleted}</span>` : null}
                </div>`;
              })}
            </div>`}
      </div>
    </div>
    <div class="thread-panel-footer">
      <${ThreadComposer} task=${task} item=${item} thread=${thread} />
    </div>
  </div>`;
}
