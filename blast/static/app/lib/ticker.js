import { itemsOf, isDirectorItem } from './board.js';

// First paint establishes a baseline. A turn that arrived and finished between polls counts too.
export function finishedDirectors(task, previous, told) {
  const states = {}, done = [];
  for (const item of itemsOf(task)) {
    if (!isDirectorItem(item, task)) continue;
    states[item.key] = item.state;
    if (item.state === 'done' && previous && previous[item.key] !== 'done' && !told[item.key]) {
      done.push(item);
      told[item.key] = true;
    }
  }
  return { states, done };
}

// Show each completion for up to 15 seconds, keeping a separate queue for each task.
export function createTicker(view, timers) {
  const queues = {};
  let current = '', shown = false, timer = null;
  const dismiss = () => { timers.clearTimeout(timer); shown = false; view.hide(); next(); };
  const next = () => {
    const item = !shown && (queues[current] || []).shift();
    if (!item) return;
    shown = true;
    view.show(item, dismiss);
    timer = timers.setTimeout(dismiss, 15000);
  };
  return { push: function(taskId, items) {
    if (taskId !== current) { timers.clearTimeout(timer); shown = false; view.hide(); current = taskId; }
    queues[taskId] = (queues[taskId] || []).concat(items);
    next();
  } };
}
