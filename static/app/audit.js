// Audit view: Buddy Auditor findings list only (newest first).
// Task settings and run health live in the ⋮ menu / settings page.
//
// task: the selected task; buddy_findings: array of {id, severity, title, body, diff, location, ref, timestamp, read}
import { html } from './html.js';
import { useState } from 'preact/hooks';
import { fmtClock } from './lib/index.js';

const SEV_LABEL = {
  problem: '高风险',
  warn: '警告',
  info: '提示',
};

function DiffBlock({ text }) {
  if (!text) return null;
  const lines = String(text).split('\n');
  return html`<pre class="audit-finding-diff">${lines.map((line, i) => {
    const cls = line.startsWith('+') ? 'audit-diff-line is-add'
      : line.startsWith('-') ? 'audit-diff-line is-del'
      : 'audit-diff-line';
    return html`<span key=${i} class=${cls}>${line}${'\n'}</span>`;
  })}</pre>`;
}

// Budget actions: quick raises and a custom cap; all are disabled while a request is in flight.
function BudgetActions({ cap, onBudget }) {
  const [val, setVal] = useState('');
  const [busy, setBusy] = useState(false);
  const valid = parseFloat(val) > 0;

  const raise = (newCap) => {
    if (busy || !(newCap > 0)) return;
    setBusy(true);
    Promise.resolve(onBudget && onBudget(newCap)).finally(() => setBusy(false));
  };

  return html`
    <button type="button" class="audit-act-btn is-primary" data-act="budget-add5" disabled=${busy}
      onClick=${() => raise(cap + 5)}>+$5</button>
    <button type="button" class="audit-act-btn" data-act="budget-add10" disabled=${busy}
      onClick=${() => raise(cap + 10)}>+$10</button>
    <span class="audit-budget-custom">
      <input type="number" class="audit-budget-input" placeholder="新上限" min="0.01" step="any"
        value=${val} disabled=${busy}
        onInput=${(e) => setVal(e.target.value)}
        onKeyDown=${(e) => { if (e.key === 'Enter') raise(parseFloat(val)); }} />
      <button type="button" class="audit-act-btn" data-act="budget-set" disabled=${busy || !valid}
        onClick=${() => raise(parseFloat(val))}>确定</button>
    </span>`;
}

// One Buddy Auditor alert card. severity drives semantic tint & left border (problem=coral red, warn=amber).
function AuditFinding({ finding, onSendToLead, onDismiss, onOpenRef, onBudget }) {
  const sev = finding.severity || 'info';
  const refPath = finding.ref || finding.path || finding.file || '';
  const ts = finding.timestamp ? fmtClock(finding.timestamp) : '';
  const isBudget = finding.kind === 'budget_high';

  return html`<article class="audit-finding" data-severity=${sev} data-finding-id=${finding.id || ''}>
    <div class="audit-finding-head">
      <span class=${'audit-sev-pill is-' + sev}>${SEV_LABEL[sev] || sev}</span>
      ${isBudget ? html`<span class="audit-finding-source">预算告警 · harness</span>` : null}
      <div class="audit-finding-title">${finding.title || ''}</div>
      ${ts ? html`<span class="audit-finding-time">${ts}</span>` : null}
    </div>
    ${finding.location ? html`<div class="audit-finding-meta">位置：<code>${finding.location}</code></div>` : null}
    ${finding.body ? html`<div class="audit-finding-body">${finding.body}</div>` : null}
    ${finding.diff ? html`<${DiffBlock} text=${finding.diff} />` : null}
    <div class="audit-finding-actions">
      ${isBudget ? html`
        <${BudgetActions} cap=${finding.max_cost_usd || 0} onBudget=${onBudget} />
      ` : html`
        <button type="button" class="audit-act-btn is-primary" data-act="send-to-lead"
          onClick=${() => onSendToLead && onSendToLead(finding)}>交给 Lead 处理</button>
      `}
      <button type="button" class="audit-act-btn" data-act="dismiss-finding"
        onClick=${() => onDismiss && onDismiss(finding)}>忽略 / 放行</button>
      ${refPath ? html`<button type="button" class="audit-act-btn" data-act="open-ref"
        onClick=${() => onOpenRef && onOpenRef(refPath)}>查看引用依据</button>` : null}
    </div>
  </article>`;
}

export function Audit({ task, onSendToLead, onDismiss, onOpenRef, onBudget }) {
  const [dismissed, setDismissed] = useState({});
  if (!task) return html`<div class="px-2 meta">No task selected.</div>`;

  // Sort buddy_findings newest-first (descending timestamp); original array unmodified
  const allFindings = (task.buddy_findings || [])
    .filter((f) => !dismissed[f.id || f.title])
    .slice()
    .sort((a, b) => (b.timestamp || 0) - (a.timestamp || 0));

  const handleDismiss = (f) => {
    const k = f.id || f.title;
    setDismissed((prev) => ({ ...prev, [k]: true }));
    if (onDismiss) onDismiss(f);
  };

  return html`<div class="audit-view">
    <div class="audit-header">
      <span class="audit-header-title">Buddy Auditor 巡检报告</span>
      <span class="audit-header-sub">${allFindings.length > 0 ? `发现 ${allFindings.length} 项待处理` : '0 项异常'}</span>
    </div>
    ${allFindings.length > 0 ? html`<div class="audit-findings-list">
      ${allFindings.map((f) => html`<${AuditFinding} key=${f.id || f.title} finding=${f}
        onSendToLead=${onSendToLead} onDismiss=${handleDismiss} onOpenRef=${onOpenRef} onBudget=${onBudget} />`)}
    </div>` : html`<div class="audit-empty">
      <span class="audit-empty-dot" aria-hidden="true"></span>
      <div>当前产出与文档对齐，0 项异常</div>
    </div>`}
  </div>`;
}
