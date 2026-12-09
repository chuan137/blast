// Backlog view rules, pure: which column a task sits in, what its card shows, which tag change a drop sends.
// Columns idea/design/ready go by the maturity tag; running/waiting/done go by task state and win over tags.

export const BACKLOG_COLUMNS = [
  { key: 'idea', title: 'Idea' },
  { key: 'design', title: 'Design' },
  { key: 'ready', title: 'Ready' },
  { key: 'running', title: 'In progress' },
  { key: 'waiting', title: 'Waiting for you' },
  { key: 'done', title: 'Done' },
];

const MATURITY = ['idea', 'design', 'ready'];  // least to most mature

// The most mature maturity tag the task carries, or null
export function maturityTag(task) {
  const tags = task.tags || [];
  let best = null;
  MATURITY.forEach((m) => { if (tags.indexOf(m) !== -1) best = m; });
  return best;
}

export function backlogColumn(task) {
  if (task.run === 'closed') return 'done';
  if (task.run === 'running') return 'running';
  if ((task.waiting_on_person || []).length || (task.blocked || []).length) return 'waiting';
  return maturityTag(task) || 'idea';
}

export function groupBacklog(tasks) {
  const out = {};
  BACKLOG_COLUMNS.forEach((c) => { out[c.key] = []; });
  (tasks || []).forEach((t) => { out[backlogColumn(t)].push(t); });
  return out;
}

function lastReportTitle(task) {
  let best = null;
  (task.turns || []).forEach((tn) => (tn.entries || []).forEach((e) => {
    if (e.action === 'REPORT' && (!best || (e.seq || 0) >= (best.seq || 0))) best = e;
  }));
  return best && best.summary && best.summary.title ? best.summary.title : '';
}

export function isUnstarted(task) { return (task.run || 'draft') === 'draft'; }

// Idea/design cards drop a title prefix that only repeats the column they sit in
const PREFIX = { idea: /^\s*(想法|idea)\s*[：:]\s*/i, design: /^\s*(设计|design)\s*[：:]\s*/i };

function cardTitle(task) {
  const re = PREFIX[backlogColumn(task)];
  return re ? String(task.title || '').replace(re, '') : task.title;
}

// The sidebar next to the board leaves out what the idea/design/ready columns already list
export function sidebarBesideBoard(tasks, currentId) {
  return (tasks || []).filter((t) => t.id === currentId || !canDropOn(backlogColumn(t)));
}

export function backlogCard(task) {
  const spent = (task.runs || []).reduce((s, r) => s + (typeof r.cost_usd === 'number' ? r.cost_usd : 0), 0);
  const lastReport = lastReportTitle(task);
  return {
    id: task.id,
    number: task.number,
    title: cardTitle(task),
    goal: String(task.goal || '').split(/\n\s*\n/)[0].trim(),
    blockedBy: task.blocked_by || [],
    spent,
    cap: task.max_cost_usd == null ? null : task.max_cost_usd,
    lastReport,
    failed: task.run !== 'closed' && /^\s*fail(ed)?\b/i.test(lastReport),
    startable: isUnstarted(task),
  };
}

export function canDropOn(columnKey) { return MATURITY.indexOf(columnKey) !== -1; }

// POST /api/tasks/config body for a drop, or null when no request is due
export function moveChange(task, columnKey) {
  if (!canDropOn(columnKey) || backlogColumn(task) === columnKey) return null;
  const old = (task.tags || []).filter((g) => MATURITY.indexOf(g) !== -1 && g !== columnKey);
  const change = { add_tags: [columnKey] };
  if (old.length) change.remove_tags = old;
  return change;
}

export function startChange(task) { return isUnstarted(task) ? { state: 'start' } : null; }

export function tagFilterTasks(tasks, tag) {
  return tag ? (tasks || []).filter((t) => (t.tags || []).indexOf(tag) !== -1) : (tasks || []).slice();
}
