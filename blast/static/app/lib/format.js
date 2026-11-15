// How times, counts and task states read on the page. Pure functions.

// Status → dot color, used everywhere a task status is shown
export function statusDot(status) {
  if (status === 'RESOLVED') return 'bg-emerald-400';
  if (status === 'EXPLORING') return 'bg-blue-400';
  if (status === 'BUDGET_LIMITED') return 'bg-amber-400';
  return 'bg-zinc-400';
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

export function plural(n, w) { return n + ' ' + w + (n === 1 ? '' : 's'); }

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
