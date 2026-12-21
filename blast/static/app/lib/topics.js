// Topic identity follows the board, never the text of a message or the model session.
// Old automatic wakes share an issue until the worker reports or is dropped.
import { entriesOf, isDirectorItem, itemsOf } from './board.js';

function plannerTopics(task) {
  const items = new Map(itemsOf(task).map(it => [it.key, it]));
  const aliases = new Map(), owners = new Map(), topics = new Map(), issues = new Map();
  function add(it) {
    if (!isDirectorItem(it, task) || topics.has(it.key)) return;
    const why = it.why || {};
    const parent = topics.get(owners.get(why.reply_to));
    const auto = why.kind && why.kind !== 'message';
    // A guide key identifies a temporary request. Its parent is the worker that may block again.
    const keys = new Set([...(why.blocked || []), ...(why.stops || [])].map(x => x.key).filter(Boolean));
    for (const guide of why.guides || []) keys.add(guide.parent || guide.key);
    const worker = auto && keys.size === 1 ? [...keys][0] : '';
    const anchorItem = why.anchor_item || parent?.anchorItem || worker;
    const id = aliases.get(why.conversation_id) || why.conversation_id || parent?.id || issues.get(worker) || it.added_id || it.key;
    if (it.added_id) aliases.set(it.added_id, id);
    if (worker) issues.set(worker, id);
    topics.set(it.key, { id, anchorItem, it });
  }
  for (const e of entriesOf(task)) {
    owners.set(e.id, e.item || e.key);
    if (e.action === 'ITEM') add(items.get(e.key));
    if (e.action === 'REPORT') issues.delete(e.item);
    if (e.action === 'DROP') for (const key of e.keys || [e.item]) issues.delete(key);
  }
  for (const it of items.values()) add(it);
  return topics;
}

// Keep each activity at its position in the stream. Topic identity only supplies
// the item that owns the discussion and the Buddy filter.
export function topicBlocks(blocks, task) {
  const planners = plannerTopics(task);
  const topics = new Map();
  return blocks.map(block => {
    const m = block.model;
    const turn = block.kind === 'buddy' && m.turn;
    const planner = block.kind === 'story' && !m.result && planners.get(m.key);
    if (!planner && !turn) return block;
    const id = planner ? planner.id : turn.conversation_id || turn.id || m.key;
    if (!topics.has(id)) topics.set(id, { id, anchorItem: '' });
    const topic = topics.get(id);
    topic.anchorItem ||= planner ? planner.anchorItem : turn.anchor_item || '';
    const diff = planner?.it?.refs?.find(ref => ref.relation === 'diff' && ref.type === 'file');
    topic.target ||= diff ? { kind: 'diff', path: diff.value } : turn?.target;
    if (turn) topic.hasBuddy = true;
    const settled = turn ? !turn.pending : ['done', 'dropped'].includes(planner.it.state) && m.activity !== 'question';
    const pinned = block.kind === 'story' && m.activity === 'request' && !!m.isDecision;
    return { kind: 'topic', key: block.key, model: { block, topic, settled, pinned } };
  });
}
