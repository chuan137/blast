// How times, counts and task states read on the page. Pure functions.

// A task is open unless its settings say run: closed (an outcome goes with closed)
export function isOpen(task) { return task.run !== 'closed'; }

// An open task with a blocked item: it waits for a person to retry or drop that item.
// Derived from the item states (`task.blocked`, /api/state), not stored as a run value.
export function isBlocked(task) {
  return task.run !== 'closed' && (task.blocked || []).length > 0;
}

// The colors are `.dot-*` in dashboard.html.
export function statusDot(task) {
  if (isBlocked(task)) return 'dot-blocked';
  if (task.overview_section === 'waiting') return 'dot-waiting';
  return 'dot-' + String((task.run === 'closed' ? task.outcome : task.run) || 'draft').toLowerCase();
}

// The one label of a task's state: `closed · OUTCOME`, `Blocked`, else its run state
export function taskStateLabel(task) {
  if (task.run === 'closed') return 'closed · ' + (task.outcome || '');
  if (isBlocked(task)) return 'Blocked';
  if ((task.inbox_completion || []).includes('merge')) return 'Merge';
  if ((task.inbox_completion || []).includes('design')) return 'Design doc';
  if (task.overview_section === 'waiting' && task.run !== 'paused') return 'Waiting for you';
  return statusLabel(task.run || 'draft');
}

export function statusLabel(status) {
  return String(status || '').toLowerCase().replace(/_/g, ' ').replace(/^./, function(c) { return c.toUpperCase(); });
}

export function taskLabel(t) {
  return t.number ? 't' + t.number : t.id;
}

export function shortAge(ts) {
  if (!ts) return '';
  var s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return 'now';
  if (s < 3600) return Math.round(s / 60) + 'm';
  if (s < 86400) return Math.round(s / 3600) + 'h';
  if (s < 86400 * 30) return Math.round(s / 86400) + 'd';
  return Math.round(s / (86400 * 30)) + 'mo';
}

export function plural(n, w) {
  if (n === 1) return '1 ' + w;
  return n + ' ' + (/[^aeiou]y$/i.test(w) ? w.slice(0, -1) + 'ies' : w + 's');
}

export function fmtClock(ts) {
  return ts ? new Date(ts * 1000).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' }) : '';
}

export function fmtFull(ts) { return ts ? new Date(ts * 1000).toLocaleString() : ''; }

export function relTime(ts) {
  var s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 45) return 'just now';
  if (s < 3600) return Math.max(1, Math.round(s / 60)) + ' min ago';
  if (s < 86400) return Math.round(s / 3600) + ' h ago';
  return Math.round(s / 86400) + ' d ago';
}
