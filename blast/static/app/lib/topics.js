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

// Preserve the first position of a topic, including when a later turn is by another agent.
// Standalone work items, event rows, result cards and attachments retain their normal shape.
export function topicBlocks(blocks, task) {
  const planners = plannerTopics(task);
  const groups = new Map(), result = [];
  for (const block of blocks) {
    const m = block.model;
    const turn = block.kind === 'buddy' && m.turn;
    const planner = block.kind === 'story' && !m.result && planners.get(m.key);
    if (!planner && !turn) { result.push(block); continue; }
    const id = planner ? planner.id : turn.conversation_id || turn.id || m.key;
    const it = planner?.it;
    const anchorItem = planner ? planner.anchorItem : turn.anchor_item;
    if (!groups.has(id)) {
      const model = { id, task, blocks: [], anchorItem: anchorItem || '', activity: true };
      groups.set(id, model);
      result.push({ kind: 'topic', key: 'topic:' + id, model });
    }
    const group = groups.get(id);
    group.anchorItem ||= anchorItem || '';
    const diff = it?.refs?.find(ref => ref.relation === 'diff' && ref.type === 'file');
    group.target ||= diff ? { kind: 'diff', path: diff.value } : turn?.target;
    group.blocks.push(block);
    if (!it || !it.why || it.why.kind === 'message' || it.why.kind === 'start' ||
        m.questions?.length || m.asks?.length || m.st !== 'done' || group.anchorItem) group.activity = false;
  }
  for (const group of groups.values()) {
    const time = b => b.kind === 'buddy' ? b.model.turn.ts : planners.get(b.model.key).it.added_at;
    group.blocks.sort((a, b) => (time(a) || 0) - (time(b) || 0));
    const first = group.blocks[0].model;
    group.title = first.turn?.question || first.label?.text || first.title || 'Discussion';
    const last = group.blocks.at(-1);
    group.recipient = last.kind === 'buddy' ? 'buddy' : 'planner';
    if (group.recipient === 'planner') group.replyTo = planners.get(last.model.key).it.added_id;
  }
  return result;
}
