// What the reader has done in the thread, kept across refreshes and task switches:
// which messages, rows and blocks are open, the reply being typed (and what it quotes).
// One signal per key, so changing one message re-renders only that message.
// The folds (expand) also survive a reload: localStorage 'blast-panels' = {v: 1, open: {key: true|false}}.
import { signal } from '@preact/signals';

export const PANELS_KEY = 'blast-panels';
export const PANELS_CAP = 500;          // stored folds; the oldest set go first
const PINNED = 'layout:';               // page layout choices (sidebar, file panel, wide diff): never pruned
const SAVE_DELAY = 200;

// The browser's storage, or null when there is none or it throws on access.
function storage() {
  try { return typeof localStorage !== 'undefined' && localStorage ? localStorage : null; } catch (e) { return null; }
}

// The saved folds as [key, boolean] pairs in the order they were set; [] for a missing or unreadable store.
export function readPanels(store = storage()) {
  try {
    const raw = store && store.getItem(PANELS_KEY);
    if (!raw) return [];
    const data = JSON.parse(raw);
    if (!data || data.v !== 1 || !data.open || typeof data.open !== 'object' || Array.isArray(data.open)) return [];
    return Object.entries(data.open).filter(([, v]) => typeof v === 'boolean');
  } catch (e) { return []; }
}

// Keep the newest `cap` entries (pinned layout keys always stay). entries: [key, value] oldest first.
export function capPanels(entries, cap = PANELS_CAP) {
  const loose = entries.filter(([k]) => !k.startsWith(PINNED));
  if (loose.length <= cap) return entries;
  const drop = new Set(loose.slice(0, loose.length - cap).map(([k]) => k));
  return entries.filter(([k]) => !drop.has(k));
}

export function writePanels(entries, store = storage()) {
  try { if (store) store.setItem(PANELS_KEY, JSON.stringify({ v: 1, open: Object.fromEntries(capPanels(entries)) })); } catch (e) { /* full or blocked: keep going */ }
}

// A keyed store whose explicitly set values are saved (debounced) and read back once at start.
export function persisted(initial, { read = readPanels, write = writePanels, delay = SAVE_DELAY } = {}) {
  const saved = new Map(read());       // insertion order = the order set; re-setting moves a key to the end
  const map = new Map();
  for (const [k, v] of saved) map.set(k, signal(v));
  let timer = null;
  const flush = () => { timer = null; write([...saved]); };
  const schedule = () => { if (!timer) timer = setTimeout(flush, delay); };
  const remember = (key, value) => {
    saved.delete(key);
    if (value !== undefined) saved.set(key, value);
    schedule();
  };
  const at = (key) => {
    let s = map.get(key);
    if (!s) { s = signal(initial); map.set(key, s); }
    return s;
  };
  return {
    get: (key) => at(key).value,
    peek: (key) => (map.has(key) ? map.get(key).peek() : initial),
    set: (key, value) => {
      const s = at(key);
      if (s.peek() !== value) s.value = value;
      if (typeof value === 'boolean' ? saved.get(key) !== value : saved.has(key)) remember(key, typeof value === 'boolean' ? value : undefined);
    },
    delete: (key) => {
      if (map.has(key)) map.get(key).value = initial;
      if (saved.has(key)) remember(key, undefined);
    },
    flush: () => { if (timer) { clearTimeout(timer); flush(); } },
  };
}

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

export const expand = persisted(undefined);   // key -> true | false | undefined (never touched); saved across reloads
// A fold set just before a reload is saved too
try { if (typeof window !== 'undefined' && window.addEventListener) window.addEventListener('pagehide', () => expand.flush()); } catch (e) { /* no window */ }
export const drafts = keyed('');        // item id -> text typed in its reply box
export const notes = keyed('');           // composer draft key -> a line under the box (why an action was refused)
export const quotes = keyed(null);        // composer draft key -> { source, lines, text } quoted into the reply
export const contexts = keyed([]);        // composer draft key -> [{ key, title }] items attached as context
export const forms = keyed(null);         // item id -> { name: value } a person edited in the item's form card
export const ticks = keyed(null);         // item id -> { name: value } sent to /api/items/check, not yet read back
export const uploads = keyed(null);   // item id -> the ref fields with a file upload in flight
// The unsent consultation follows its item across the stream and the item view.
export const consultations = keyed('');
