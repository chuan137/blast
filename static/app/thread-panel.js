// Right panel: Full-height Slack-style thread drawer for a main-thread item.
// Shows a compact sticky header (← 返回时间线, branch title, status/cost summary,
// default-collapsed "输入·输出表单 ▸" toggle), sub-tabs (对话 / 文件 / 改动),
// flat Slack message rows for agent runs & user replies, inline amber Auditor alerts,
// and a docked bottom reply composer.
//
// Rendered by window.blastUI.renderThreadPanel(container, { task, itemKey, ctx, onClose, onReply }).
import { html } from './html.js';
import { useState } from 'preact/hooks';
import { expand } from './store.js';
import {
  branchThread, composerModel, itemThread, threadArtifacts,
  inputContext, outputContext, ROLE_HUE,
} from './lib/index.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');

const STATE_LABELS = {
  running: '进行中', done: '已完成', blocked: '已阻塞',
  you: '需决定', planned: '待执行', waiting: '等待中', ready: '就绪',
};

// Expanded run detail: model, duration, inputContext entries, outputContext entries, cost.
// Always renders [data-cost] for test assertions.
function RunDetail({ task, itemKey, turn: t }) {
  const cost = typeof t.cost === 'number' ? '$' + t.cost.toFixed(3) : '—';
  const secs = t.secs != null ? t.secs + 's' : null;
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

// Collapsible IO drawer in the header (collapsed by default so chat gets 75-85% height).
function ThreadIoDrawer({ task, itemKey }) {
  const inCtx = inputContext(task, itemKey, null) || [];
  const outCtx = outputContext(task, itemKey, [], null) || [];
  if (!inCtx.length && !outCtx.length) {
    return html`<div class="thread-io-drawer"><span class="thread-panel-reason">暂无输入/输出表单</span></div>`;
  }
  return html`<div class="thread-io-drawer">
    ${inCtx.length > 0 ? html`<div class="run-detail-section">
      <div class="run-detail-label run-detail-section-head">输入提示 / 输入表单</div>
      ${inCtx.map((r, i) => html`<div key=${i} class="run-detail-ctx-row">
        ${r.kind === 'instruction' ? html`<span class="run-detail-instruction">${r.text}</span>` : null}
        ${r.kind === 'prompt' ? html`<span class="run-detail-ref">${r.label || r.path}</span>` : null}
        ${r.kind === 'ref' ? html`<span class="run-detail-ref">${r.path || (r.ref && r.ref.value) || ''}</span>` : null}
        ${r.kind === 'after' ? html`<span class="run-detail-after">after: ${r.label}</span>` : null}
        ${r.kind === 'field' ? html`<span class="run-detail-field">${r.name}: ${String(r.value || '')}</span>` : null}
      </div>`)}
    </div>` : null}
    ${outCtx.length > 0 ? html`<div class="run-detail-section">
      <div class="run-detail-label run-detail-section-head">输出表单</div>
      ${outCtx.map((r, i) => html`<div key=${i} class="run-detail-ctx-row">
        ${r.kind === 'diff' ? html`<span class="run-detail-diff">${r.files} +${r.added} −${r.deleted}</span>` : null}
        ${r.kind === 'file' ? html`<span class="run-detail-file">${r.label || r.path}</span>` : null}
        ${r.kind === 'ref' ? html`<span class="run-detail-ref">${typeof r.ref === 'object' ? r.ref.value : String(r.ref || '')}</span>` : null}
        ${r.kind === 'field' ? html`<span class="run-detail-field">${r.name}: ${String(r.value || '')}</span>` : null}
      </div>`)}
    </div>` : null}
  </div>`;
}

// One agent run as a flat Slack message row: 30px rounded-square avatar, role, turn tag, status, cost, summary.
function RunCard({ card, task, itemKey }) {
  const [open, setOpen] = useState(false);
  const t = card.turn;
  const role = t.role || t.author || 'agent';
  const hue = ROLE_HUE[role] || 'var(--text-faint)';
  const cost = typeof t.cost === 'number' ? '$' + t.cost.toFixed(3) : '—';
  const outcome = t.outcome || (t.report ? 'done' : t.blocked ? 'blocked' : t.finish ? 'ran' : 'running');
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

// A REPORT record row: shows the REPORT summary title cleanly.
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
      <span class="run-card-outcome is-done">report</span>
    </div>
    ${title ? html`<div class="run-card-summary">${title}</div>` : null}
  </div>`;
}

// A user reply row: flat Slack message style.
function ReplyCard({ card }) {
  const r = card.r;
  const text = r.text || '';
  return html`<div class="reply-card">
    <span class="reply-card-av" aria-hidden="true">你</span>
    <div class="reply-card-body">${text || '(回复)'}</div>
  </div>`;
}

// Tab bar for the thread panel (对话 / 文件 N / 改动 N).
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

// The reply composer at the bottom of the thread panel.
function ThreadComposer({ task, item, thread, onReply }) {
  const [text, setText] = useState('');
  const [sending, setSending] = useState(false);
  const comp = item ? composerModel(task, item, thread) : { visible: false, reason: '无法回复' };
  if (!comp.visible && !comp.reason) return null;
  if (!comp.visible) {
    return html`<div class="thread-panel-reason">${comp.reason}</div>`;
  }
  const submit = async (act) => {
    const val = text.trim();
    if (!val || sending || !onReply) return;
    setSending(true);
    try {
      const ok = await onReply(act, val);
      if (ok !== false) setText('');
    } finally {
      setSending(false);
    }
  };
  return html`<div class="thread-panel-composer-wrap">
    ${comp.reason ? html`<div class="thread-panel-reason">${comp.reason}</div>` : null}
    <textarea class="thread-panel-composer"
      placeholder=${comp.placeholder || '针对此支线追问或回复…'}
      value=${text}
      disabled=${sending}
      onInput=${(e) => setText(e.target.value)}
      onKeyDown=${(e) => {
        if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && !e.isComposing) {
          e.preventDefault();
          const primary = (comp.buttons || []).find(b => b.kind === 'primary') || (comp.buttons || [])[0];
          if (primary) submit(primary.act);
        }
      }}
      rows="2"></textarea>
    <div class="thread-panel-buttons">
      ${(comp.buttons || []).map(b => html`<button key=${b.act} type="button"
        disabled=${sending}
        onClick=${() => submit(b.act)}
        class=${'tp-btn is-' + (b.kind || 'default')}>${b.label}</button>`)}
    </div>
  </div>`;
}

export function ThreadPanel({ task, itemKey, ctx, onClose, onReply }) {
  const [tab, setTab] = useState('chat');

  const item = (task.items || []).find(it => it.key === itemKey) || null;
  const thread = item ? itemThread(task, itemKey) : null;
  const branch = branchThread(task, itemKey);

  // Persist IO drawer toggle per task+item so live refreshes never force-collapse user state
  const ioStoreKey = 'tp-io:' + (task.id || '') + ':' + itemKey;
  const ioOpen = expand.get(ioStoreKey) === true;
  const toggleIo = () => expand.set(ioStoreKey, !ioOpen);

  const cards = (branch.cards || []).filter(c =>
    c.kind === 'turn' || c.kind === 'reply' ||
    (c.kind === 'record' && c.e && c.e.action === 'REPORT')
  );

  // Inline Buddy Auditor findings referencing this item (if any)
  const itemFindings = (task.buddy_findings || []).filter(f =>
    f && (f.item === itemKey || (f.location && String(f.location).includes(itemKey)))
  );

  const artifacts = item && thread ? threadArtifacts(item, thread) : [];
  const fileArts = artifacts.filter(a => !a.diff);
  const gitFiles = (item && item.git && item.git.files) || [];
  const filesCount = fileArts.length;
  const diffCount = gitFiles.length;

  const state = (item && item.state) || 'planned';
  const stateLabel = STATE_LABELS[state] || state;
  const costStr = item && typeof item.cost_usd === 'number' && item.cost_usd > 0 ? '$' + item.cost_usd.toFixed(2) : '';
  const turnsCount = cards.filter(c => c.kind === 'turn').length;

  return html`<div class="thread-panel-inner">
    <div class="thread-panel-head">
      <div class="thread-panel-head-top">
        <button type="button" class="thread-panel-back" data-act="close-thread" onClick=${() => onClose && onClose()}>← 返回时间线</button>
        <button type="button" class="thread-panel-close" aria-label="关闭线程" title="关闭线程" onClick=${() => onClose && onClose()}>×</button>
      </div>
      <div class="thread-panel-title">${item ? (item.headline || item.title || item.key) : itemKey}</div>
      <div class="thread-panel-meta-row">
        <span class="run-status" data-state=${state}>${stateLabel}</span>
        ${turnsCount > 0 ? html`<span>${turnsCount} 轮运行</span>` : null}
        ${costStr ? html`<span>${costStr}</span>` : null}
        <button type="button" class="thread-io-toggle" data-act="toggle-io" aria-expanded=${String(ioOpen)} onClick=${toggleIo}>
          输入·输出表单 ${ioOpen ? '▾' : '▸'}
        </button>
      </div>
    </div>
    ${ioOpen ? html`<${ThreadIoDrawer} task=${task} itemKey=${itemKey} />` : null}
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
        ${itemFindings.map(f => html`<div key=${f.id || f.title} class="audit-finding" data-severity=${f.severity || 'warn'} style="margin: 8px 14px; padding: 10px 12px;">
          <div class="audit-finding-title" style="font-size: 12.5px;">⚠ Buddy Auditor：${f.title || ''}</div>
          ${f.body ? html`<div class="audit-finding-body" style="font-size: 12px;">${f.body}</div>` : null}
        </div>`)}
      </div>
      <div class="thread-panel-files" style=${tab !== 'files' ? 'display:none' : ''}>
        ${fileArts.length === 0
          ? html`<div class="thread-panel-empty">暂无文件</div>`
          : html`<div class="files-list">
              ${fileArts.map(a => html`<div key=${a.path} class="files-list-row" style="cursor:pointer"
                onClick=${() => ctx && ctx.openFile && ctx.openFile(a.path)}>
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
                return html`<div key=${path || i} class="files-list-row" style="cursor:pointer"
                  onClick=${() => ctx && ctx.openDiff && ctx.openDiff(itemKey, path)}>
                  <span class="files-list-name">${name || path}</span>
                  ${added || deleted ? html`<span class="files-list-changes">+${added} −${deleted}</span>` : null}
                </div>`;
              })}
            </div>`}
      </div>
    </div>
    <div class="thread-panel-footer">
      <${ThreadComposer} task=${task} item=${item} thread=${thread} onReply=${onReply} />
    </div>
  </div>`;
}
