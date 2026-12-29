// Audit view: Buddy findings list only (newest first).
// Task settings and run health have been moved to the ⋮ menu / settings page.
//
// task: the selected task; buddy_findings: array of {id, severity, title, body, timestamp, read}
import { html } from './html.js';

// One buddy finding card. severity drives the left-border color (CSS: problem=pink, warn=amber).
function AuditFinding({ finding }) {
  return html`<div class="audit-finding" data-severity=${finding.severity || 'info'}>
    <div class="audit-finding-title">${finding.title || ''}</div>
    ${finding.body ? html`<div class="audit-finding-body">${finding.body}</div>` : null}
  </div>`;
}

export function Audit({ task }) {
  if (!task) return html`<div class="px-2 meta">No task selected.</div>`;
  // Sort buddy_findings newest-first (descending timestamp); original array unmodified
  const findings = (task.buddy_findings || []).slice().sort((a, b) => (b.timestamp || 0) - (a.timestamp || 0));
  return html`<div class="audit-view">
    ${findings.length > 0 ? html`<div class="audit-findings-list">
      ${findings.map((f) => html`<${AuditFinding} key=${f.id || f.title} finding=${f} />`)}
    </div>` : html`<div class="px-2 meta">暂无审计发现。</div>`}
  </div>`;
}
