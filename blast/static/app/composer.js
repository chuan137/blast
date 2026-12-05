// The reply composer: a text box with `@` / `#` / `[[` completion, a quote chip, and the buttons the
// item's state allows. What is typed and quoted lives in the store under `draftKey`, so it survives
// refreshes and switching items. The thread view docks it under the thread; the main timeline's
// inline quick reply reuses it with `compact`.
//
// props:
//   draftKey      store key of the draft and the quote (e.g. 't14:fix')
//   buttons       [{ act, label, kind: 'primary' | 'ghost' | '', title, confirm }] (lib/thread.js composerModel);
//                 a button with `confirm` (what it does, in words) first shows that line with Confirm / Cancel
//   onAction      (act, text) => Promise<boolean> | boolean: text is the quote block plus what was
//                 typed (lib/thread.js composeText); true clears the draft and the quote
//   candidates    (trigger, query) => [{ value, label, hint }], or null for no completion
//   target        { key, label, onClear } when the reply goes to a step below the thread's root: a chip above the box
//   status        { tone, text }: a line above the box (a question's state); Start fresh and Open session
//                 sit on its right as icon buttons whose label shows on hover
//   lead          nodes at the footer's left, after the triggers
//   trail         nodes in the footer's right group, before the buttons (the Task Composer's play/pause)
//   placeholder, compact (one line: Enter sends), disabled, note (a line under the box), autoFocus,
//   onEscape      Esc in the box (with no completion list open) calls this instead of leaving the box
import { useState, useRef, useEffect } from 'preact/hooks';
import { html } from './html.js';
import { Icon } from './icons.js';
import { drafts, quotes, contexts, notes } from './store.js';
import { tokenAt, applyCompletion, composeText, quoteLabel } from './lib/thread.js';

const cx = (...parts) => parts.filter(Boolean).join(' ');
const TRIGGERS = ['@', '#', '[['];
const TRIGGER_TIP = { '@': 'Cite item as context', '#': 'Cite a record', '[[': 'Cite a ref' };
// Session tools sit above the box on the right, as icons; the label slides out on hover / focus
const TOOL_ACTS = { session: true };

export function Composer({ lead, trail, target, requireTarget, onPickTarget, onPickQuote, status, draftKey, buttons, onAction, candidates, placeholder, compact, disabled, note, autoFocus, onEscape }) {
  const value = drafts.get(draftKey);
  const quote = quotes.get(draftKey);
  const ctxList = contexts.get(draftKey) || [];
  const removeContext = (key) => {
    const next = ctxList.filter((c) => c.key !== key);
    if (next.length) contexts.set(draftKey, next);
    else contexts.delete(draftKey);
  };
  const [popState, setPop] = useState(null);   // { key, token, list, sel }: a list for another draft is not shown
  const pop = popState && popState.key === draftKey ? popState : null;
  const [busy, setBusy] = useState(false);
  const [armedState, setArmed] = useState(null);   // { key, act }: the button whose consequence is shown, waiting for Confirm
  const armed = armedState && armedState.key === draftKey ? (buttons || []).find((b) => b.act === armedState.act && b.confirm) || null : null;
  const box = useRef(null);
  const pendingCaret = useRef(null);

  useEffect(() => {
    if (pendingCaret.current !== null && box.current) {
      box.current.focus();
      box.current.setSelectionRange(pendingCaret.current, pendingCaret.current);
      pendingCaret.current = null;
    }
  });
  useEffect(() => { if (autoFocus && box.current) box.current.focus(); }, [draftKey]);

  const complete = (text, caret) => {
    const token = candidates ? tokenAt(text, caret) : null;
    const list = token ? candidates(token.trigger, token.query) : [];
    setPop(token && list.length ? { key: draftKey, token, list, sel: 0 } : null);
  };
  const setText = (text, caret) => {
    drafts.set(draftKey, text);
    if (caret !== undefined) pendingCaret.current = caret;
  };
  const onInput = (e) => {
    const el = e.currentTarget;
    drafts.set(draftKey, el.value);
    notes.delete(draftKey);
    complete(el.value, el.selectionStart);
  };
  const pick = (c) => {
    if (onPickQuote && pop && pop.token.trigger === 'quote') {
      setPop(null);
      onPickQuote(c.key || c.label);
      return;
    }
    if (onPickTarget && pop && pop.token.trigger === '@') {
      const cleaned = (value.slice(0, pop.token.start) + value.slice(pop.token.end)).replace(/^\s+/, '');
      setPop(null);
      drafts.set(draftKey, cleaned);
      notes.delete(draftKey);
      onPickTarget(c.key || c.label);
      return;
    }
    const r = applyCompletion(value, pop.token, c.value);
    setPop(null);
    setText(r.text, r.caret);
  };
  const run = (act, confirmed) => {
    if (busy || disabled) return;
    if (requireTarget && !target && act !== 'session') {
      notes.set(draftKey, 'Use @ to pick who should handle this reply.');
      if (box.current) box.current.focus();
      return;
    }
    const btn = (buttons || []).find((b) => b.act === act);
    if (btn && btn.confirm && !confirmed) { setArmed({ key: draftKey, act: act }); return; }
    const prefix = ctxList.map((c) => '@' + c.key).filter((tok) => !value.includes(tok)).join(' ');
    const fullText = prefix ? (value ? prefix + ' ' + value : prefix) : value;
    const out = onAction(act, act === 'session' ? '' : composeText(fullText, quote));
    const done = (ok) => {
      setBusy(false);
      if (ok) setArmed(null);   // a refusal (a note is missing, say) keeps the line up to confirm again
      if (ok && act !== 'session') { drafts.delete(draftKey); quotes.delete(draftKey); contexts.delete(draftKey); setPop(null); }  // copying the command keeps the draft
    };
    if (out && typeof out.then === 'function') { setBusy(true); out.then(done, () => setBusy(false)); }
    else done(out);
  };
  const primary = (buttons || []).find((b) => b.kind === 'primary');
  const onKey = (e) => {
    if (pop) {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        const n = pop.list.length;
        setPop({ ...pop, sel: (pop.sel + (e.key === 'ArrowDown' ? 1 : n - 1)) % n });
        return;
      }
      if (e.key === 'Enter' || e.key === 'Tab') { e.preventDefault(); pick(pop.list[pop.sel]); return; }
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); setPop(null); return; }
    }
    if (e.key === 'Escape' && onEscape) { e.preventDefault(); e.stopPropagation(); onEscape(); return; }
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && primary) { e.preventDefault(); run(primary.act); }
  };
  const insertTrigger = (t) => {
    const el = box.current;
    const at = el ? el.selectionStart : value.length;
    const pre = value.slice(0, at), lead = pre && !/\s$/.test(pre) ? ' ' : '';
    const text = pre + lead + t + value.slice(at);
    const caret = at + lead.length + t.length;
    setText(text, caret);
    complete(text, caret);
  };

  const openQuotePicker = () => {
    if (!candidates) return;
    const list = candidates('@', '') || [];
    if (list.length) setPop({ key: draftKey, token: { trigger: 'quote', start: 0, end: 0 }, list, sel: 0 });
    if (box.current) box.current.focus();
  };
  const missingTarget = !!(requireTarget && !target);
  const hasPayload = !!(String(value || '').trim() || quote || ctxList.length);
  const canSend = !missingTarget && hasPayload;
  const tools = (buttons || []).filter((b) => TOOL_ACTS[b.act]);
  const actions = (buttons || []).filter((b) => !TOOL_ACTS[b.act]).sort((a, b) => (a.kind === 'primary') - (b.kind === 'primary'));   // the primary button ends the row
  const top = status || tools.length ? html`<div class="cmp-top">
    ${status ? html`<div class=${cx('cmp-status', 'is-' + status.tone)}>${status.text}</div>` : null}
    <span class="cmp-gap"></span>
    ${tools.map((b) => html`<button type="button" key=${b.act} data-act=${b.act} class="cmp-tool" aria-label=${b.label}
      disabled=${busy || !!disabled} onClick=${() => run(b.act)}>
      <${Icon} name=${b.act === 'session' ? 'copy' : 'reopen'} class=${cx('cmp-tool-i', b.act === 'session' && 'is-static')} />
      <span class="cmp-tool-l">${b.act === 'session' ? b.label + ' · copy command' : b.label}</span></button>`)}
  </div>` : null;

  const to = target ? html`<div class="cmp-target" data-target=${target.key} title=${target.label || target.key}>
    <span class="cmp-ctx-pill is-target"><span class="cmp-ctx-at">@</span><span class="cmp-ctx-k">${target.display || (target.role ? target.role + ' · ' + target.key : target.label)}</span>
    ${target.onClear ? html`<button type="button" class="cmp-x" aria-label="Clear reply target" onClick=${target.onClear}>×</button>` : null}</span></div>` : null;

  return html`${top}<div class=${cx('cmp', compact && 'is-compact', disabled && 'is-disabled')} data-draft=${draftKey}>
    ${pop ? html`<div class="cmp-pop" role="listbox">${pop.list.map((c, i) => html`
      <div key=${c.value} role="option" aria-selected=${String(i === pop.sel)} class=${cx('cmp-opt', i === pop.sel && 'is-sel')}
        onMouseDown=${(e) => { e.preventDefault(); pick(c); }}>
        <span class="cmp-opt-l">${c.label}</span>${c.hint ? html`<span class="cmp-opt-h">${c.hint}</span>` : null}</div>`)}</div>` : null}
    <textarea ref=${box} class="cmp-in" rows=${compact ? 1 : 2} placeholder=${placeholder || 'Reply…'} value=${value}
      disabled=${!!disabled} onInput=${onInput} onKeyDown=${onKey} onBlur=${() => setTimeout(() => setPop(null), 100)}
      onClick=${(e) => complete(e.currentTarget.value, e.currentTarget.selectionStart)}></textarea>
    ${armed ? html`<div class="cmp-confirm" role="alert"><span class="cmp-confirm-t"><b>${armed.label.replace(/…$/, '')}:</b> ${armed.confirm}</span>
      <button type="button" class="cmp-btn is-ghost" data-act="cancel" onClick=${() => setArmed(null)}>Cancel</button>
      <button type="button" class="cmp-btn is-primary" data-act="confirm" disabled=${busy || !!disabled} onClick=${() => run(armed.act, true)}>Confirm</button></div>` : null}
    <div class="cmp-foot">
      ${to}
      ${ctxList.map((c) => html`<span key=${c.key} class="cmp-ctx-pill" data-ctx=${c.key} title=${c.title || c.key}>
        <span class="cmp-ctx-at">❝</span><span class="cmp-ctx-k">${c.key}</span>
        <button type="button" class="cmp-x" aria-label=${'Remove ' + c.key + ' from quote'} onClick=${() => removeContext(c.key)}>×</button>
      </span>`)}
      ${quote ? html`<span class="cmp-quote" title=${quote.text}>❝ ${quoteLabel(quote)}
        <button type="button" class="cmp-x" aria-label="Remove quote" onClick=${() => quotes.delete(draftKey)}>×</button></span>` : null}
      ${candidates && onPickQuote ? html`<button type="button" class="cmp-trig" title="Quote an item as context"
        disabled=${!!disabled} onMouseDown=${(e) => e.preventDefault()} onClick=${openQuotePicker}>“</button>` : null}
      ${candidates ? (onPickTarget ? TRIGGERS : TRIGGERS.filter((t) => t !== '@')).map((t) => html`<button type="button" key=${t} class="cmp-trig" title=${t === '@' ? 'Reply to an agent' : TRIGGER_TIP[t]}
        disabled=${!!disabled} onClick=${() => insertTrigger(t)}>${t}</button>`) : null}
      ${notes.get(draftKey) ? html`<span class="cmp-err" role="alert">${notes.get(draftKey)}</span>` : null}
      ${note ? html`<span class="cmp-note">${note}</span>` : null}
      ${lead || null}
      <span class="cmp-gap"></span>
      ${trail || null}
      ${actions.map((b) => {
        const isPrimary = b.kind === 'primary';
        const unready = isPrimary && (missingTarget || (b.act !== 'retry' && !canSend));
        const warn = isPrimary && !unready && target && target.tone === 'warn';
        return html`<button type="button" key=${b.act} data-act=${b.act} title=${b.title || null}
          class=${cx('cmp-btn', isPrimary && 'is-primary', unready && 'is-unready', warn && 'is-warn', b.kind === 'ghost' && 'is-ghost')}
          disabled=${busy || !!disabled} onClick=${() => run(b.act)}>
          ${b.label}${isPrimary ? ' ↵' : null}</button>`;
      })}
    </div>
  </div>`;
}

// The docked Task Composer (#item-dock on the Main Timeline): the box that messages the planner
// and the play/pause drive control in its footer. model: lib/thread.js taskDockModel.
export function TaskDock({ model, onDrive, ...composer }) {
  const status = html`<span class="cmp-drive-s">${model.status}</span>`;   // inside the bar when there is no box
  const drive = model.drive.map((d) => html`<button type="button" key=${d.act} data-act=${d.act} class=${cx('cmp-btn', d.kind === 'primary' ? 'is-primary' : 'is-ghost')}
      onClick=${() => onDrive(d.change)}>${d.label}</button>`);
  // no box to type in: the state on the left, its one control on the right
  if (!model.input) return html`<div class="cmp cmp-drive-only">${status}<span class="cmp-gap"></span>${drive}</div>`;
  // the box: its state above it (when any); Pause, Start fresh and Send sit together at the footer's right
  return html`<${Composer} ...${composer} status=${model.status ? { tone: 'dock', text: model.status } : null} trail=${drive} buttons=${model.buttons} placeholder=${model.placeholder} />`;
}
