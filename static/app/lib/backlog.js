// Backlog view rules, pure: which column a task sits in, what its card shows, which tag change a drop sends.
// Columns idea/design/ready go by the maturity tag; running/waiting/done go by task state and win over tags.
import { itemHeadline } from './item-io.js';
import { ROLE_HUE } from './models.js';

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
  if (task.overview_section !== undefined) return task.overview_section || maturityTag(task) || 'idea';
  if (task.run === 'closed') return 'done';
  if (task.run === 'running') return 'running';
  if ((task.waiting_on_person || []).length || (task.blocked || []).length || task.run === 'paused') return 'waiting';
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
    over: task.max_cost_usd != null && task.run !== 'closed' && spent > Number(task.max_cost_usd),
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

// ---- The overview: what runs now, what needs a person, what just finished ----

function itemTitle(task, key) {
  const it = (task.items || []).find((i) => i.key === key);
  return it ? itemHeadline(it) : (key || '');
}

// A running task: who works on which item, since when, and how far its items are
export function nowCard(task) {
  const run = task.active_run || null;
  const role = (run && run.role) || '';
  const counts = task.work_item_counts || null;
  return Object.assign(backlogCard(task), {
    role, hue: ROLE_HUE[role] || 'var(--text-faint)',
    step: run ? itemTitle(task, run.item) : '',
    since: (run && run.started_at) || null,
    done: counts ? counts.done : null, total: counts ? counts.total : null,
  });
}

// Why a task in "Needs you" waits: an open question, a blocked item, or a pause; null for any other task
export function attentionReason(task) {
  const q = task.waiting_on_person || [], b = task.blocked || [];
  if (q.length) return { kind: 'question', label: 'Question', detail: q.map((k) => itemTitle(task, k)).join(' · ') };
  if (b.length) return { kind: 'blocked', label: 'Blocked', detail: b.map((k) => itemTitle(task, k)).join(' · ') };
  const completion = task.inbox_completion || [];
  if (completion.includes('merge')) return { kind: 'merge', label: 'Merge', detail: '' };
  if (completion.includes('design')) return { kind: 'design', label: 'Design doc', detail: '' };
  if (task.run === 'paused') return { kind: 'paused', label: 'Paused', detail: task.held && task.held !== 'Paused' ? task.held : '' };
  return null;
}

// When a closed task last moved: its newest event or run end (seconds), or 0
export function closedAt(task) {
  let t = 0;
  (task.events || []).forEach((e) => { if (typeof e.timestamp === 'number' && e.timestamp > t) t = e.timestamp; });
  (task.runs || []).forEach((r) => { if (typeof r.finished_at === 'number' && r.finished_at > t) t = r.finished_at; });
  return t;
}

// Closed tasks, newest first
export function recentDone(tasks) {
  return (tasks || []).filter((t) => t.run === 'closed').map((t) => [closedAt(t), t])
    .sort((a, b) => b[0] - a[0]).map((x) => x[1]);
}

export function doneCard(task) {
  return Object.assign(backlogCard(task), { outcome: task.outcome || 'RESOLVED', at: closedAt(task) });
}
