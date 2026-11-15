// Draws HTML strings as Preact nodes, with no wrapper elements.
//
// Parts of the page still build their markup as strings (the thread's messages, cards and
// story blocks). Setting innerHTML with them throws every node away on each refresh; this
// parses a string once, turns it into Preact nodes, and lets Preact diff it against the last
// render instead. The DOM it produces is the one innerHTML would have made, so the CSS that
// relies on siblings (`.msg + .msg`, `.stream > .day-sep:first-child`) keeps working, and a
// block can later be replaced by a real component without touching its neighbours.
import { h, Component, Fragment } from 'preact';

// Attributes that mean "on" by being present
const BOOLEAN = new Set(['open', 'disabled', 'checked', 'selected', 'hidden', 'readonly', 'required', 'multiple', 'autofocus']);

// Inline handlers (onclick="toggleMsg(this)") become functions, run the way the browser runs
// the attribute: `this` is the element, `event` the event, free names resolve globally.
const compiled = new Map();
function inlineHandler(code) {
  let fn = compiled.get(code);
  if (!fn) {
    const run = new Function('event', code);
    fn = function (event) { return run.call(event.currentTarget, event); };
    compiled.set(code, fn);
  }
  return fn;
}

function convert(node) {
  if (node.nodeType === 3) return node.data;
  if (node.nodeType !== 1) return null;  // comments
  const tag = node.localName;
  const props = {};
  for (const { name, value } of node.attributes) {
    if (name.startsWith('on')) props[name] = inlineHandler(value);
    else if (BOOLEAN.has(name)) props[name] = true;
    else props[name] = value;
  }
  // Text other code rewrites in place (relative times) is set as a whole, so a re-render
  // replaces what that code wrote instead of patching a text node it already replaced.
  if (node.hasAttribute('data-since') || node.hasAttribute('data-age')) {
    props.dangerouslySetInnerHTML = { __html: node.innerHTML };
    return h(tag, props);
  }
  // A form field's text is a value the person may have changed: make it a value so a render
  // that clears the draft also clears what is shown.
  if (tag === 'textarea') {
    props.value = node.textContent;
    return h(tag, props);
  }
  return h(tag, props, ...Array.from(node.childNodes, convert));
}

export function htmlToNodes(html) {
  const t = document.createElement('template');
  t.innerHTML = html;
  return Array.from(t.content.childNodes, convert).filter((n) => n !== null);
}

// One block of markup. Unchanged markup is not parsed or diffed again.
export class Block extends Component {
  shouldComponentUpdate(next) { return next.html !== this.props.html; }
  render({ html }) { return h(Fragment, null, ...htmlToNodes(html)); }
}

// The thread: blocks of markup under one `.stream`. Switching task starts a fresh stream.
// blocks: [{ key, html }]
export function Stream({ blocks, taskId, emptyHtml }) {
  if (!blocks.length) return h(Block, { key: 'empty', html: emptyHtml });
  return h('div', { class: 'stream', key: taskId },
    blocks.map((b) => h(Block, { key: b.key, html: b.html })));
}
