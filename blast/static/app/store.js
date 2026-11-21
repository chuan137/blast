// What the reader has done in the thread, kept across refreshes and task switches:
// which messages, rows and blocks are open, the reply being typed (and what it quotes), and diffs fetched so far.
// One signal per key, so changing one message re-renders only that message.
import { signal } from '@preact/signals';

function keyed(initial) {
  const map = new Map();
  const at = (key) => {
    let s = map.get(key);
    if (!s) { s = signal(initial); map.set(key, s); }
    return s;
  };
  return {
    // Reading inside a component subscribes it to this key.
    get: (key) => at(key).value,
    // Reading outside a component, without subscribing.
    peek: (key) => (map.has(key) ? map.get(key).peek() : initial),
    set: (key, value) => { const s = at(key); if (s.peek() !== value) s.value = value; },
    delete: (key) => { if (map.has(key)) map.get(key).value = initial; },
  };
}

export const expand = keyed(undefined);   // key -> true | false | undefined (never touched)
export const drafts = keyed('');          // item id -> text typed in its reply box
export const diffs = keyed(undefined);    // diff ref -> { loading } | { content } | { error }
export const notes = keyed('');           // composer draft key -> a line under the box (why an action was refused)
export const quotes = keyed(null);        // composer draft key -> { source, lines, text } quoted into the reply
export const forms = keyed(null);         // item id -> { name: value } a person edited in the item's form card
