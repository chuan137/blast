// "Waiting for you" rules: tasks with the latest activity first.
// Four kinds: a finished task to merge, an open question card, a design document handed in, or a blocked item to retry or drop.
// A task that fits several kinds gets one row per kind. Each row names the card a click should land on (`target`).
// A question that is a to-do list carries its unticked to-dos (`todos`), ticked from the row itself.

import { itemHeadline } from './item-io.js';
import { checklistModel } from './cards.js';
import { taskLastActivity } from './board.js';

export const INBOX_KINDS = {
  policy: { label: 'Permission' },
  merge: { label: 'Merge' },
  ask: { label: 'Question' },
  design: { label: 'Design doc' },
  blocked: { label: 'Blocked' },
};

const num = (v) => (typeof v === 'number' && isFinite(v) ? v : null);

function entriesOf(task) {
  const out = [];
  (task.turns || []).forEach((tn) => (tn.entries || []).forEach((e) => out.push(e)));
  return out;
}

// Latest timestamp among the task's entries that pass `pick`, or null
function latest(task, pick) {
  let best = null;
  entriesOf(task).forEach((e) => {
    const ts = num(e.timestamp);
    if (ts !== null && pick(e) && (best === null || ts > best)) best = ts;
  });
  return best;
}

const itemsOf = (task) => task.items || [];
const itemOf = (task, key) => itemsOf(task).find((i) => i.key === key) || { key };

const finishedAt = (task) => latest(task, (e) => e.action === 'REPORT');
const oneLine = (s) => String(s || '').split(/\n/)[0].trim();

export function inboxRows(task) {
  if (!task || task.run === 'closed') return [];
  const base = { taskId: task.id, number: task.number, task: task.title || task.id,
    activityAt: taskLastActivity(task) };
  const rows = [];
  for (const request of policyRequests(task)) {
    if (request.status !== 'pending') continue;
    rows.push({ ...base, kind: 'policy', key: task.id + ':policy:' + request.id, request,
      title: request.resource, note: request.reason, since: request.timestamp,
      target: { item: request.item, selector: '[data-policy="' + request.id + '"]' } });
  }
  (task.waiting_on_person || []).forEach((key) => {
    const it = itemOf(task, key);
    const list = checklistModel(it);
    const missing = list ? list.extras.filter((f) => f.required && f.error).map((f) => f.label || f.name) : [];
    rows.push({ ...base, kind: 'ask', key: task.id + ':ask:' + key, title: itemHeadline(it),
      ...(list ? { item: key, todos: list.rows.filter((r) => !r.checked), missing } : null),
      note: oneLine(it.input_prompt || it.goal) || 'A question waits for your answer', since: num(it.added_at),
      target: { item: key, selector: '[data-card="' + key + '"]' } });
  });
  (task.blocked || []).forEach((key) => {
    const it = itemOf(task, key);
    const at = latest(task, (e) => e.action === 'BLOCKED' && e.item === key);
    rows.push({ ...base, kind: 'blocked', key: task.id + ':blocked:' + key, title: itemHeadline(it),
      note: oneLine(it.result) || 'Blocked: retry or drop it', since: at !== null ? at : num(it.added_at),
      target: { item: key, selector: '[data-card="' + key + '"], [data-card-item="' + key + '"]' } });
  });
  const completion = task.inbox_completion || [];
  if (completion.includes('merge')) {
    rows.push({ ...base, kind: 'merge', key: task.id + ':merge', title: base.task,
      note: 'Work is done: review and merge the branch', since: finishedAt(task),
      target: { item: null, tab: 'changes' } });
  }
  if (completion.includes('design')) {
    rows.push({ ...base, kind: 'design', key: task.id + ':design', title: base.task,
      note: 'Design document handed in: read it, then close or reply', since: finishedAt(task),
      target: { item: null, tab: 'files' } });
  }
  return rows;
}

// Latest activity first, falling back to the wait start when no activity is recorded.
export function sortInbox(rows) {
  const at = (row) => row.activityAt || row.since || 0;
  return rows.slice().sort((a, b) => at(b) - at(a));
}

export function collectInbox(tasks) {
  const rows = [];
  (tasks || []).forEach((t) => inboxRows(t).forEach((r) => rows.push(r)));
  return sortInbox(rows);
}

// "3h" style wait; '' when the start is unknown. `now` and `since` in seconds
export function waitLabel(since, now) {
  if (since === null || since === undefined) return '';
  const s = Math.max(0, Math.round(now - since));
  if (s < 60) return 'just now';
  if (s < 3600) return Math.floor(s / 60) + 'm';
  if (s < 86400) return Math.floor(s / 3600) + 'h';
  return Math.floor(s / 86400) + 'd';
}

export function policyRequests(task) {
  const events = task.events || [];
  const ended = new Set(events.filter(e => e.action === 'AGENT_FINISHED').map(e => e.started));
  const decisions = new Map(events.filter(e => e.action === 'POLICY_DECISION').map(e => [e.request, e.decision]));
  const used = new Set(events.filter(e => e.action === 'POLICY_USED').map(e => e.request));
  return events.filter(e => e.action === 'POLICY_REQUEST').map(e => {
    const choice = decisions.get(e.id);
    const expired = ended.has(e.started) || task.run === 'closed';
    const status = choice === 'deny' ? 'Denied'
      : choice === 'once' && used.has(e.id) ? 'Allowed once · used'
      : expired ? (choice ? 'Approved · expired' : 'Expired')
      : choice === 'once' ? 'Allowed once' : choice === 'run' ? 'Allowed for this run' : 'pending';
    return { ...e, status };
  });
}
