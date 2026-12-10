// "Waiting for you" rules, pure: what needs a person's hand, oldest wait first.
// Five kinds: a finished task to merge, an open question card, a design document handed in, a blocked item to retry or drop,
// and an open Buddy finding. A closed task only has the last.
// A task that fits several kinds gets one row per kind. Each row names the card a click should land on (`target`).
// A question that is a to-do list carries its unticked to-dos (`todos`), ticked from the row itself.

import { checklistModel } from './cards.js';

export const INBOX_KINDS = {
  merge: { label: 'Merge' },
  ask: { label: 'Question' },
  design: { label: 'Design doc' },
  blocked: { label: 'Blocked' },
  buddy: { label: 'Buddy' },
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

// Every item done and nothing waits on a person: the work is finished but the task is still open
export function isFinishedOpen(task) {
  if (task.run === 'closed') return false;
  if ((task.waiting_on_person || []).length || (task.blocked || []).length) return false;
  if (task.drained_waiting) return true;
  const items = itemsOf(task);
  return items.length > 0 && items.every((i) => i.state === 'done');
}

const finishedAt = (task) => latest(task, (e) => e.action === 'REPORT');
const oneLine = (s) => String(s || '').split(/\n/)[0].trim();

export function inboxRows(task) {
  if (!task) return [];
  const base = { taskId: task.id, number: task.number, task: task.title || task.id };
  const rows = (task.buddy_findings || []).map((f) => ({ ...base, kind: 'buddy', key: task.id + ':buddy:' + f.turn_id,
    turn: f.turn_id, severity: f.severity, title: f.title, note: base.task, since: num(f.ts),
    target: { item: null, selector: '[data-eid^="buddy:' + task.id + ':' + f.turn_id + ':"]' } }));
  if (task.run === 'closed') return rows;
  (task.waiting_on_person || []).forEach((key) => {
    const it = itemOf(task, key);
    const list = checklistModel(it);
    const missing = list ? list.extras.filter((f) => f.required && f.error).map((f) => f.label || f.name) : [];
    rows.push({ ...base, kind: 'ask', key: task.id + ':ask:' + key, title: it.title || key,
      ...(list ? { item: key, todos: list.rows.filter((r) => !r.checked), missing } : null),
      note: oneLine(it.goal) || 'A question waits for your answer', since: num(it.added_at),
      target: { item: key, selector: '[data-card="' + key + '"]' } });
  });
  (task.blocked || []).forEach((key) => {
    const it = itemOf(task, key);
    const at = latest(task, (e) => e.action === 'BLOCKED' && e.item === key);
    rows.push({ ...base, kind: 'blocked', key: task.id + ':blocked:' + key, title: it.title || key,
      note: oneLine(it.result) || 'Blocked: retry or drop it', since: at !== null ? at : num(it.added_at),
      target: { item: key, selector: '[data-card="' + key + '"], [data-card-item="' + key + '"]' } });
  });
  if (isFinishedOpen(task)) {
    if (task.worktree && !task.merge) {
      rows.push({ ...base, kind: 'merge', key: task.id + ':merge', title: base.task,
        note: 'Work is done: review and merge the branch', since: finishedAt(task),
        target: { item: null, selector: '[data-changes-card]' } });
    }
    if ((task.tags || []).indexOf('design') !== -1) {
      rows.push({ ...base, kind: 'design', key: task.id + ':design', title: base.task,
        note: 'Design document handed in: read it, then close or reply', since: finishedAt(task),
        target: { item: null, selector: '[data-changes-card]' } });
    }
  }
  return rows;
}

// Oldest wait first; rows with no time last (keeping their order)
export function sortInbox(rows) {
  return rows.map((r, i) => [r, i]).sort((a, b) => {
    const x = a[0].since, y = b[0].since;
    if (x === null && y === null) return a[1] - b[1];
    if (x === null) return 1;
    if (y === null) return -1;
    return x - y || a[1] - b[1];
  }).map((p) => p[0]);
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
