// Cost, cache and context health of runs (blast/core/telemetry.py), from each run's `health` in task.runs.
import { html } from './html.js';

const KINDS = [['first', 'First run'], ['rework', 'Rework'], ['cold_reload', 'Cold reload']];
const usd = (n) => '$' + n.toFixed(2);
const count = (n) => n.toLocaleString('en-US');

export const healthOf = (task, runId) => ((task.runs || []).find((r) => r.started === runId) || {}).health || null;

// The finished runs' cost as one bar in three segments: first runs, rework, cold reloads
export function CostStack({ runs }) {
  const done = (runs || []).filter((r) => r.health);
  const sums = KINDS.map(([kind, label]) => ({ kind, label,
    usd: done.reduce((n, r) => n + (r.health.category === kind && typeof r.cost_usd === 'number' ? r.cost_usd : 0), 0) }));
  const total = sums.reduce((n, s) => n + s.usd, 0);
  if (!total) return null;
  return html`<div class="rh-cost">
    <div class="rh-bar" role="img" aria-label=${sums.map((s) => s.label + ' ' + usd(s.usd)).join(', ')}>
      ${sums.map((s) => html`<div key=${s.kind} class=${'rh-seg is-' + s.kind} data-seg=${s.kind} style=${'width:' + (s.usd / total * 100) + '%'}></div>`)}
    </div>
    <div class="rh-legend">${sums.map((s) => html`<span key=${s.kind}><i class=${'is-' + s.kind}></i>${s.label} ${usd(s.usd)}</span>`)}</div>
  </div>`;
}

export function RunBadges({ health }) {
  return (health?.warnings || []).map((w) => html`<span key=${w} class="msg-chip is-amber" data-warning=${w}>${w.replaceAll('_', ' ')}</span>`);
}

function Table({ title, head, rows, attr }) {
  return html`<div data-detail=${attr}><div class="rh-h">${title}</div><table class="rh-table">
    <thead><tr>${head.map((h) => html`<th key=${h}>${h}</th>`)}</tr></thead>
    <tbody>${rows.map((r) => html`<tr key=${r[0]}>${r.map((c, i) => html`<td key=${i}>${c}</td>`)}</tr>`)}</tbody>
  </table></div>`;
}

// Folded: the run's prompt sections and the refs it read. A measurement the run lacks is not shown.
export function RunDetails({ health }) {
  const sections = Object.entries(health?.prompt_sections || {}).sort((a, b) => b[1] - a[1]);
  const reads = health?.refs_read || [];
  if (!sections.length && !reads.length) return null;
  return html`<details class="rh-details"><summary>Run context</summary>
    ${sections.length ? html`<${Table} attr="sections" title="Prompt sections" head=${['section', 'chars']}
      rows=${sections.map(([name, n]) => [name, count(n)])} />` : null}
    ${reads.length ? html`<${Table} attr="refs" title="Refs read" head=${['file', 'reads', 'chars']}
      rows=${reads.map((r) => [r.path, r.reads, typeof r.chars === 'number' ? count(r.chars) : '-'])} />` : null}
  </details>`;
}

// Badges and details of one run; nothing for a run with neither
export function RunHealth({ health }) {
  if (!health) return null;
  return html`<div class="rh-run">
    ${health.warnings.length ? html`<div class="rh-badges"><${RunBadges} health=${health} /></div>` : null}
    <${RunDetails} health=${health} />
  </div>`;
}

// The Audit page's section: the cost bar, then every finished run with its warnings and context
export function TaskHealth({ task }) {
  const done = (task.runs || []).filter((r) => r.health);
  if (!done.length) return null;
  return html`<section class="rh">
    <h2>Run health</h2>
    <${CostStack} runs=${done} />
    ${done.map((r) => html`<div key=${r.started} class="rh-row" data-run=${r.started}>
      <div class="rh-row-head"><b>${r.item || r.role}</b> <span class="msg-muted">${r.started}${typeof r.cost_usd === 'number' ? ' · ' + usd(r.cost_usd) : ''}${typeof r.health.cache_hit === 'number' ? ' · cache ' + Math.round(r.health.cache_hit * 100) + '%' : ''}</span></div>
      <${RunHealth} health=${r.health} />
    </div>`)}
  </section>`;
}
