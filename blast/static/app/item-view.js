// The thread view of one item (docs/design/work-item-ui-unification.md §4): the item as one card (ItemFullCard),
// then its discussion — replies with their quotes, the agent's comments, a divider per session. The page docks the composer under it.
//
// props: { task, item, thread (lib/thread.js itemThread), composerReason, ctx }
// ctx: { openFile(key), openDiff(item), fileModel(f), copyText(text) }
import { Fragment } from 'preact';
import { html } from './html.js';
import { expand } from './store.js';
import { useTick } from './hooks.js';
import { Icon } from './icons.js';
import { FileLinks } from './file-link.js';
import { HumanCard } from './question-card.js';
import { SpeakerMark, SpeakerName } from './blocks.js';
import {
  ROLE_HUE, ITEM_MARK, renderLead, renderRich, cleanLead, entryFiles, fmtClock, fmtFull, plural,
  pendingLabel, OUTCOME_WORD, renderReplyText, turnHeadline, itemsOf, renderInline,
  formTone, speakerModel, isMessageBlock, askerOf, workingLine, storyState, hasCard,
  storyItems, renderStoryBlock, inThread,
} from './lib/index.js';

const raw = (markup) => ({ __html: markup });
const cx = (...parts) => parts.filter(Boolean).join(' ');
const lead = (s) => renderLead(cleanLead(String(s || '').trim()));
const STATE_TONE = { blocked: 'amber', you: 'amber', running: 'blue', done: 'green' };

// The left column every message shares with the main thread: an agent's role dot or a person's face, all on
// one centre line, and the text starting at the same edge after it.
function Gutter({ speaker }) {
  // an agent's message has a filled dot in its role colour; a person's a hollow ring: no face here
  if (speaker.person) return html`<div class="th-gutter"><span class="msg-ring" title=${speaker.title} aria-hidden="true"></span></div>`;
  return html`<div class="th-gutter"><${SpeakerMark} speaker=${speaker} /></div>`;
}

// A step's diff: one click opens it in the Changes tab (the one diff view, app/changes.js)
function DiffLink({ git, item, ctx }) {
  if (!git || !git.diff_ref || !(git.files || []).length || !item) return null;
  return html`<button type="button" class="sb-diff th-diff" data-diff=${item} title="Open this diff in the Changes tab"
    onClick=${() => ctx.openDiff(item)}>± ${plural(git.files.length, 'file')} · <span class="dv-a">+${git.added || 0}</span> <span class="dv-d">−${git.deleted || 0}</span></button>`;
}

function Failure({ t }) {
  const f = t.failure;
  return html`<div class="th-fail">
    <div class="th-fail-h"><b>${f.outcome}</b>${f.subtype ? html` · <span class="mono">${f.subtype}</span>` : null}
      ${t.resumeFailed ? html` · no session could be resumed and no agent started` : null}</div>
    ${t.resumeFailed ? html`<div class="th-fail-hint">Start fresh opens a new session with your reply.</div>` : null}
  </div>`;
}

function turnMeta(t) {
  const m = [fmtClock(t.ts)];
  if (t.secs !== null) m.push(t.secs + 's');
  if (t.cost !== null) m.push('$' + t.cost.toFixed(3));
  return m.join(' · ');
}

function Turn({ t, folded, itemKey, taskId, ctx }) {
  const key = 'turn:' + taskId + ':' + itemKey + ':' + t.n;
  const stored = expand.get(key);
  const open = stored !== undefined ? stored : !folded;
  const sp = speakerModel({ author: t.role || t.author });
  const word = t.failure && t.outcome === t.failure.outcome ? t.failure.outcome : OUTCOME_WORD[t.outcome] || t.outcome;
  const kindTag = t.kind === 'reply' ? 'reply turn' : t.kind === 'restart' ? 'restart' : '';
  if (!open) {
    return html`<article class="th-msg is-folded" data-turn=${t.n}>
      <${Gutter} speaker=${sp} />
      <div class="th-fold" role="button" tabindex="0" title="Show this turn" onClick=${() => expand.set(key, true)}
        onKeyDown=${(e) => { if (e.key === 'Enter') expand.set(key, true); }}>
        <${SpeakerName} speaker=${sp} />
        <span class="th-faint">turn ${t.n} · ${word} · ${fmtClock(t.ts)}</span>
        <span class="th-fold-pv">${turnHeadline(t)}</span><span class="th-chev">▸</span>
      </div></article>`;
  }
  const rep = t.report, files = rep ? entryFiles(rep).map(ctx.fileModel) : [];
  const note = t.outcome === 'running' && t.notes.length ? t.notes[t.notes.length - 1] : null;
  return html`<article class=${cx('th-msg', t.outcome === 'running' && 'is-running')} data-turn=${t.n} title=${t.sid ? 'session ' + t.sid : null}>
    <${Gutter} speaker=${sp} />
    <div class="th-body">
      <div class="th-msg-head">
        <${SpeakerName} speaker=${sp} />
        ${t.model ? html`<span class="th-faint">${t.model}</span>` : null}
        <span class="th-faint">turn ${t.n}${kindTag ? ' · ' + kindTag : ''} · ${turnMeta(t)}</span>
        ${t.outcome === 'running' ? html`<span class="th-working"><${Icon} name="dots" /> working</span>` : null}
        ${folded ? html`<button type="button" class="th-fold-btn" title="Fold this turn" onClick=${() => expand.set(key, false)}>▾</button>` : null}
      </div>
      ${rep ? html`<div class="th-text" dangerouslySetInnerHTML=${raw(lead(rep.summary))}></div>` : null}
      ${t.blocked ? html`<div class="th-q is-blocked"><b>Blocked</b> · <span dangerouslySetInnerHTML=${raw(renderInline(String(t.blocked.reason || t.blocked.summary || '')))}></span></div>` : null}
      ${t.failure ? html`<${Failure} t=${t} />` : null}
      ${note ? html`<div class="th-text th-faint" dangerouslySetInnerHTML=${raw(renderInline(String(note.summary || '')))}></div>` : null}
      ${t.outcome === 'ran' && !t.failure ? html`<div class="th-faint">The run ended without a report.</div>` : null}
      ${files.length || (t.git && (t.git.files || []).length) ? html`<div class="th-files">
        <${FileLinks} files=${files} cls="th-file-links" ctx=${ctx} /><${DiffLink} git=${t.git} item=${itemKey} ctx=${ctx} /></div>` : null}
    </div>
  </article>`;
}

function Reply({ r, item, keys }) {
  const sp = speakerModel({ ...r.e, action: 'HUMAN_REPLY' });
  const pend = item.role === 'human' ? '' : pendingLabel(r, item);
  return html`<article class="th-msg is-reply" data-reply=${r.e.id}>
    <${Gutter} speaker=${sp} />
    <div class="th-body">
      <div class="th-msg-head">
        <${SpeakerName} speaker=${sp} />
        <span class="th-faint" title=${fmtFull(r.e.timestamp)}>${fmtClock(r.e.timestamp)}</span>
        ${r.fresh ? html`<span class="th-tag">start fresh</span>` : null}
        ${r.reject ? html`<span class="th-tag is-amber">rejected</span>` : null}
        ${pend ? html`<span class="th-tag is-blue">${pend}</span>` : null}
      </div>
      ${r.parts.map((p, i) => p.kind === 'quote'
        ? html`<div key=${i} class="th-quote">${p.src ? html`<span class="src">${p.src}</span>` : null}${p.text}</div>`
        : html`<div key=${i} class="th-text" dangerouslySetInnerHTML=${raw(renderReplyText(p.text, keys))}></div>`)}
    </div>
  </article>`;
}

// The agent's answer to a person's reply: a comment like the person's (author, time, a filled dot), the
// conclusion it proposes under it. While its turn runs: one quiet line with a counter. Failed: one muted line.
function Comment({ c, keys, ctx }) {
  useTick(c.running ? 1000 : 3600000);
  const sp = speakerModel({ author: c.author });
  if (c.running) {
    const w = workingLine(c.startTs, Date.now() / 1000);
    return html`<article class="th-msg is-comment-run" data-comment=${c.id}>
      <${Gutter} speaker=${sp} />
      <div class="th-body"><div class="th-wait"><${SpeakerName} speaker=${sp} /> <span class="th-faint">${w.text}</span>
        ${w.hint ? html` <span class="th-faint">· ${w.hint}</span>` : null}</div></div>
    </article>`;
  }
  if (c.failure) {
    const f = c.failure, why = [f.outcome, f.subtype, f.reason].filter(Boolean).join(' · ');
    return html`<div class="th-cfail" data-comment=${c.id} title=${why}>
      <span>${c.resumeFailed ? 'agent session lost' : 'agent failed'}</span>
      <span class="th-faint th-cfail-why">${c.resumeFailed ? 'no session could be resumed' : f.reason || f.outcome}</span>
      ${c.latest && c.resumeFailed ? html`<button type="button" class="th-cfail-btn" data-act="fresh" onClick=${ctx.focusComposer}
        title="Write your reply below and press Start fresh: it opens a new session">Start fresh</button>` : null}
      ${c.latest && !c.resumeFailed ? html`<button type="button" class="th-cfail-btn" data-act="retry_comment" onClick=${() => ctx.retryComment()}
        title="Run the agent's answer again">Retry</button>` : null}
    </div>`;
  }
  return html`<article class="th-msg is-comment" data-comment=${c.id} title=${c.sid ? 'session ' + c.sid : null}>
    <${Gutter} speaker=${sp} />
    <div class="th-body">
      <div class="th-msg-head"><${SpeakerName} speaker=${sp} />
        <span class="th-faint" title=${fmtFull(c.ts)}>${fmtClock(c.ts)}</span></div>
      <div class="th-text" dangerouslySetInnerHTML=${raw(renderReplyText(c.text, keys))}></div>
      ${c.resolution ? html`<div class="th-concl"><span class="th-concl-l">Proposed conclusion</span>
        <span dangerouslySetInnerHTML=${raw(renderReplyText(c.resolution, keys))}></span></div>` : null}
    </div>
  </article>`;
}

// The agent's question to the person, a comment addressed to @you (its result above it is the thread's head)
// When asking was all its run did, the ask stands for that turn: the turn's meta in the head, its files below.
function Ask({ b, keys, itemKey, ctx }) {
  const sp = speakerModel({ author: b.author === 'planner' ? 'claude-planner' : b.author });
  const t = b.turn;
  const files = t ? entryFiles(b.e).map(ctx.fileModel) : [];
  return html`<article class="th-msg is-ask" data-ask=${b.e.id} data-turn=${t ? t.n : null} title=${t && t.sid ? 'session ' + t.sid : null}>
    <${Gutter} speaker=${sp} />
    <div class="th-body">
      <div class="th-msg-head"><${SpeakerName} speaker=${sp} />
        ${t && t.model ? html`<span class="th-faint">${t.model}</span>` : null}
        <span class="th-faint" title=${fmtFull(b.e.timestamp)}>${t ? 'turn ' + t.n + ' · asks · ' + turnMeta(t) : 'asks · ' + fmtClock(b.e.timestamp)}</span></div>
      <div class="th-text"><span class="mention">@you</span> <span dangerouslySetInnerHTML=${raw(renderReplyText(b.text, keys))}></span></div>
      ${files.length || (t && b.git && (b.git.files || []).length) ? html`<div class="th-files">
        <${FileLinks} files=${files} cls="th-file-links" ctx=${ctx} /><${DiffLink} git=${t && b.git} item=${itemKey} ctx=${ctx} /></div>` : null}
    </div>
  </article>`;
}

// A person closed the thread. Their note is a message like any other (name pill, time, text); a close
// without a note is one small line.
function Resolved({ b, keys }) {
  const sp = speakerModel(b.e);
  if (!b.note) {
    return html`<div class="th-resolved" data-resolved=${b.e.id} title=${fmtFull(b.e.timestamp)}>
      <span>Resolved · ${b.how} by ${sp.person ? 'you' : sp.name} · ${fmtClock(b.e.timestamp)}</span></div>`;
  }
  return html`<article class="th-msg is-resolved" data-resolved=${b.e.id}>
    <${Gutter} speaker=${sp} />
    <div class="th-body">
      <div class="th-msg-head">
        <${SpeakerName} speaker=${sp} />
        <span class="th-faint" title=${fmtFull(b.e.timestamp)}>${fmtClock(b.e.timestamp)}</span>
        <span class="th-tag is-green" title="Closed the thread">${b.how}</span>
      </div>
      <div class="th-text" dangerouslySetInnerHTML=${raw(renderReplyText(b.note, keys))}></div>
    </div>
  </article>`;
}

// Slack's line under a thread's first message: "4 in thread" and a rule
function ReplyCount({ n }) {
  return html`<div class="th-count"><span>${inThread(n)}</span></div>`;
}

function Record({ e }) {
  const sp = speakerModel(e);
  const text = e.action === 'ASK' ? e.question || e.summary : e.reason || e.summary || e.text;
  return html`<article class="th-msg">
    <${Gutter} speaker=${sp} />
    <div class="th-body">
      <div class="th-msg-head"><${SpeakerName} speaker=${sp} />
        <span class="th-faint">${String(e.action || '').toLowerCase()} · ${fmtClock(e.timestamp)}</span></div>
      <div class="th-text" dangerouslySetInnerHTML=${raw(lead(text))}></div>
    </div>
  </article>`;
}

// Where a child item sits (work-item-forms.md §3.1): a link back to the parent item whose thread holds it.
// (A parent's own children render as standalone cards in the subthread stream below, not repeated here.)
function Nest({ task, item }) {
  const parent = item.parent ? itemsOf(task).find((i) => i.key === item.parent) : null;
  if (!parent) return null;
  const link = (i) => html`<a key=${i.key} class=${cx('th-nest-i', 'is-' + i.state)} href=${'#' + encodeURIComponent(task.id) + '/' + encodeURIComponent(i.key)}>${i.title || i.key}</a>`;
  return html`<div class="th-nest" data-nest=${item.key}>
    <span class="th-nest-l">Inside</span> ${link(parent)}
  </div>`;
}

const goalOf = (item) => String(item.goal || item.title || item.key);

// The declared input of the item: the goal after its title (first line or truncated prefix), else the payload's target and success
// criterion, then the creator-locked fields other than the goal.
function inputOf(item) {
  const fullGoal = goalOf(item).trim();
  const rawFirstLine = fullGoal.split('\n')[0].trim();
  let first = String(item.title || rawFirstLine || item.key).trim();
  let restLines = fullGoal.split('\n').slice(1).join('\n').trim();
  if (rawFirstLine.length > 120) {
    if (first === rawFirstLine) {
      const m = /[.!?](?=\s)/.exec(rawFirstLine.slice(0, 120));
      if (m && m.index >= 16) first = rawFirstLine.slice(0, m.index).trim();
      else {
        const cut = rawFirstLine.slice(0, 121), at = cut.lastIndexOf(' ');
        first = (at >= 24 ? cut.slice(0, at) : rawFirstLine.slice(0, 120)).replace(/[\s,;:.\-–—]+$/, '') + '…';
      }
    }
    const prefix = first.replace(/…$/, '');
    const leftover = rawFirstLine.startsWith(prefix) ? rawFirstLine.slice(prefix.length).replace(/^[\s.!?;:,\-–—]+/, '').trim() : rawFirstLine;
    restLines = [leftover, restLines].filter(Boolean).join('\n\n');
  }
  const goal = restLines;
  const p = item.payload;
  const target = typeof p === 'string' ? p : p && typeof p === 'object' ? p.target || p.prompt || '' : '';
  const success = p && typeof p === 'object' ? p.success || '' : '';
  const body = goal || (String(target).trim() !== first ? String(target).trim() : '');
  const values = (item.form && item.form.values) || {};
  const isLocked = (f) => (f.locked !== undefined ? !!f.locked : f.fill === 'creator');
  const locked = ((item.form && item.form.fields) || []).filter((f) => isLocked(f) && f.fill !== 'person')
    .map((f) => ({ name: f.label || f.name, value: f.value !== undefined && f.value !== null && f.value !== '' ? f.value : values[f.name] }))
    .filter((f) => !(f.value === undefined || f.value === null || f.value === '' || (Array.isArray(f.value) && !f.value.length)));
  return { first, body, success: String(success).trim(), locked };
}

const showVal = (v) => (Array.isArray(v) ? v.join(', ') : typeof v === 'object' && v ? JSON.stringify(v) : String(v));

// The filled output fields of the form (role fields only): short values as tags, long text as structured sections.
function formRows(item) {
  const vals = (item.form && item.form.values) || {};
  const rows = Object.keys(vals)
    .filter((k) => { const v = vals[k]; return !(v === undefined || v === null || v === '' || (Array.isArray(v) && !v.length)); })
    .map((k) => [k, showVal(vals[k])]);
  const isShort = ([, v]) => v.length <= 40 && v.indexOf('\n') < 0;
  return { short: rows.filter(isShort), long: rows.filter((r) => !isShort(r)) };
}

// Short outcome values as chips (the Output header row); long text as structured sections below the lead.
function FormTags({ item }) {
  const { short } = formRows(item);
  return short.length ? html`<span class="th-card-tags">${short.map(([k, v]) => html`<span key=${k} class=${cx('th-card-tag', formTone(k, v) && 'is-' + formTone(k, v))} data-field=${k}>[${k}: ${v}]</span>`)}</span>` : null;
}
function FormValues({ item }) {
  const { long } = formRows(item);
  if (!long.length) return null;
  return html`<div class="th-card-fields">
    ${long.map(([k, v]) => html`<div key=${k} class="th-card-sec" data-field=${k}>
      <div class="th-card-k">${k}</div>
      <div class="th-card-v th-text" dangerouslySetInnerHTML=${raw(renderRich(v))}></div>
    </div>`)}
  </div>`;
}

// What an unfinished item still owes: its agent-fillable output fields (quiet strip; nothing when it has none).
// Note: Field.to_dict() omits defaults (fill="agent", locked=None), so missing fill means agent.
function FormSchema({ item }) {
  const fields = ((item.form && item.form.fields) || []).filter((f) => {
    const fill = f.fill || 'agent';
    const locked = f.locked !== undefined ? !!f.locked : fill === 'creator';
    return fill === 'agent' && !locked;
  });
  if (!fields.length) return null;
  return html`<div class="th-form-schema"><span class="th-form-schema-l">Form to fill</span>
    ${fields.map((f) => html`<span key=${f.name} class="th-form-field" data-field=${f.name} title=${f.label || null}>${f.name}${f.required ? html`<b>*</b>` : null}${f.type === 'choice' && (f.options || []).length ? html`<i> (${f.options.join('|')})</i>` : null}</span>`)}</div>`;
}

function PriorAttempt({ t, itemKey, taskId }) {
  const key = 'prior:' + taskId + ':' + itemKey + ':' + t.n;
  const open = !!expand.get(key);
  const word = t.failure && t.outcome === t.failure.outcome ? t.failure.outcome : OUTCOME_WORD[t.outcome] || t.outcome;
  const e = t.report || t.blocked;
  return html`<div class=${cx('th-prior', open && 'is-open')} data-prior=${t.n}>
    <div class="th-fold" role="button" tabindex="0" title=${open ? 'Fold this attempt' : 'Show this attempt'} onClick=${() => expand.set(key, !open)}
      onKeyDown=${(ev) => { if (ev.key === 'Enter') expand.set(key, !open); }}>
      <span class="th-chev">${open ? '▾' : '▸'}</span>
      <span class="th-faint">turn ${t.n} · ${word} · ${fmtClock(t.ts)}</span>
      ${turnHeadline(t) ? html`<span class="th-fold-pv">— ${turnHeadline(t)}</span>` : null}
    </div>
    ${open ? html`<div class="th-prior-body">
      ${e ? html`<div class="th-text" dangerouslySetInnerHTML=${raw(lead(e.reason || e.summary))}></div>` : null}
      ${t.failure ? html`<${Failure} t=${t} />` : null}
      ${!e && !t.failure ? html`<div class="th-faint">The run ended without a report.</div>` : null}
    </div>` : null}
  </div>`;
}

// One line of execution facts under the output. parts: strings or vnodes.
function Foot({ parts }) {
  const ps = parts.filter(Boolean);
  return ps.length ? html`<div class="th-card-foot">${ps.map((p, i) => html`<${Fragment} key=${i}>${i ? ' · ' : ''}${p}<//>`)}</div>` : null;
}

function nextTarget(task, item, ctx) {
  const n = item.next_chosen;
  const key = Array.isArray(n) ? n[0] : n;
  if (!key) return html`<span class="th-next" data-next="planner">next → planner</span>`;
  if (key === 'done') return html`<span class="th-next" data-next="done">next → done</span>`;
  return html`<a class="th-next" data-next=${key} href=${'#' + encodeURIComponent(task.id) + '/' + encodeURIComponent(key)}>next → ${key}</a>`;
}

function CopySid({ sid, ctx }) {
  return html`<${Fragment}>session ${shortSid(sid)} <button type="button" class="th-copy" title=${'Copy ' + sid} onClick=${() => ctx.copyText(sid)}>copy</button><//>`;
}
const shortSid = (sid) => String(sid || '').slice(0, 8);

// The declared goal body directly under the title (same plain style as the main timeline; no boxed BRIEF chrome).
// A long goal of a finished item folds quietly with an inline toggle so the eye lands on the thread/output.
function Brief({ inp, itemKey, taskId, done }) {
  const len = (inp.body || '').length + (inp.success || '').length;
  const long = len > 320 || (inp.body || '').split('\n').length > 4;
  const key = 'brief:' + taskId + ':' + itemKey;
  const stored = expand.get(key);
  const folded = done && long && !stored;
  return html`<div class=${cx('th-card-in', folded && 'is-folded')}>
    <div class="th-card-in-body">
    ${inp.body ? html`<div class="th-text" dangerouslySetInnerHTML=${raw(renderRich(cleanLead(inp.body)))}></div>` : null}
    ${inp.success ? html`<div class="th-card-success"><span class="th-card-k">Success criterion</span> <span dangerouslySetInnerHTML=${raw(renderInline(inp.success))}></span></div>` : null}
    ${inp.locked.map((f) => {
      const v = showVal(f.value);
      return v.length <= 60 && v.indexOf('\n') < 0
        ? html`<div key=${f.name} class="th-card-kv"><span class="th-card-k">${f.name}</span><span class="th-card-v" dangerouslySetInnerHTML=${raw(renderInline(v))}></span></div>`
        : html`<div key=${f.name} class="th-card-sec"><div class="th-card-k">${f.name}</div><div class="th-card-v th-text" dangerouslySetInnerHTML=${raw(renderRich(v))}></div></div>`;
    })}
    </div>
    ${done && long ? html`<button type="button" class="th-fold-btn" title=${folded ? 'Show the full goal' : 'Fold the goal'} onClick=${() => expand.set(key, !stored)}>${folded ? '▸ show more' : '▾ show less'}</button>` : null}
  </div>`;
}

// A yielded child work item rendered as a flat Slack thread message (`.th-msg.is-child`, no nested box):
// role dot in the gutter, role pill + clickable child title + time, output summary, diff/files/thread link.
function ChildMessage({ task, item, blk, ctx }) {
  const m = renderStoryBlock(task, blk).model;
  const human = item.role === 'human';
  const sp = human
    ? { person: true, name: 'You', title: 'human' }
    : { person: false, name: m.role || 'agent', hue: m.hue, title: m.model || m.role || 'agent' };
  const open = (e) => { e.preventDefault(); ctx.openItem(item.key); };
  const href = '#' + encodeURIComponent(task.id) + '/' + encodeURIComponent(item.key);
  return html`<article class=${cx('th-msg', 'is-child', 'is-' + m.st)} data-child=${item.key} data-eid=${m.eid}>
    <${Gutter} speaker=${sp} />
    <div class="th-body">
      <div class="th-msg-head">
        ${m.ask ? html`<span class="sb-who sb-asker" style=${'--sb-hue: ' + m.ask.hue}>${m.ask.name ? m.ask.name + ' ' : ''}${m.ask.verb}</span>`
          : html`<span class="sb-who" style=${'--sb-hue: ' + m.hue} title=${m.model || null}>${m.role}</span>`}
        <a class="th-child-title" href=${href} onClick=${open} title="Open this item's thread">${m.title}</a>
        ${m.tag ? html`<span class="th-tag">${m.tag}</span>` : null}
        ${m.meta ? html`<span class="th-faint th-out-time" title=${m.metaTip || null}>${m.meta}</span>` : null}
        ${m.files && m.files.length ? html`<${FileLinks} files=${m.files} cls="sb-files" ctx=${ctx} />` : null}
        ${m.acts && m.acts.session ? html`<button type="button" class="sb-copy" onClick=${() => ctx.copyText(m.acts.session)}
          title=${'Copy session: ' + m.acts.session} aria-label="Copy session"><${Icon} name="copy" /></button>` : null}
      </div>
      ${m.card ? html`<div class="th-child-card"><${HumanCard} task=${m.card.task} item=${m.card.item} thread=${m.card.thread} ctx=${ctx} inThread=${false} hideGoal=${true} /></div>` : null}
      ${m.bodyHtml ? html`<div class="th-text" dangerouslySetInnerHTML=${raw(m.bodyHtml)}></div>` : null}
      ${m.diff ? html`<button type="button" class="sb-diff" data-diff=${m.diff.item} title="Open this diff in the Changes tab"
        onClick=${() => ctx.openDiff(m.diff.item)}>± ${m.diff.files} · <span class="dv-a">+${m.diff.added}</span> <span class="dv-d">−${m.diff.deleted}</span></button>` : null}
      ${m.thread && (m.thread.label || m.thread.note) ? html`<div class="sb-thread">
        ${m.thread.label ? html`<button type="button" class="sb-thread-link" title="Open this item's thread"
          onClick=${() => ctx.openItem(m.thread.key)}><${Icon} name="reply" />${m.thread.label}</button>` : null}
        ${m.thread.note ? html`<span class="sb-thread-note">${m.thread.note}</span>` : null}
      </div>` : null}
    </div>
  </article>`;
}

// The item's output / resolution: for a single-pass item (N=0, `!inStream`), sits cleanly below the goal inside
// `ItemFullCard`; when the subthread has yielded children or replies (`inStream`), renders as a flat Slack thread
// message (`.th-msg.is-output`) aligned on the same gutter as children and human replies.
function ItemOutput({ task, item, thread, ctx, inStream }) {
  const human = item.role === 'human';
  const st = item.state === 'done' ? 'done' : storyState(item);
  const card = thread.card || {}, pt = card.primaryTurn, out = card.output;
  const hasForm = hasCard(item), open = human && item.state !== 'done' && item.state !== 'dropped';
  const rep = pt && pt.report;
  const files = rep ? entryFiles(rep).map(ctx.fileModel) : out && out.e ? entryFiles(out.e).map(ctx.fileModel) : [];
  const git = (pt && pt.git) || item.git;
  const sid = pt ? pt.sid : '';
  const rid = (rep && rep.id) || (out && out.e && out.e.id) || '';
  const finishTs = pt && pt.finish && pt.finish.timestamp ? pt.finish.timestamp : (out && out.e && out.e.timestamp) || (rep && rep.timestamp) || 0;
  const model = pt && pt.model;
  const turns = item.turns || thread.turns.length;
  const cost = typeof item.cost_usd === 'number' && item.cost_usd > 0 ? '$' + item.cost_usd.toFixed(3) : pt && pt.cost !== null && pt.cost !== undefined ? '$' + pt.cost.toFixed(3) : '';
  const files_ = files.length || (git && (git.files || []).length) ? html`<div class="th-files">
    <${FileLinks} files=${files} cls="th-file-links" ctx=${ctx} /><${DiffLink} git=${git} item=${item.key} ctx=${ctx} /></div>` : null;
  const sp = human
    ? { person: true, name: out && out.author && !/^human$/i.test(out.author) ? out.author : 'You', title: (out && out.author) || 'human' }
    : { person: false, name: item.role || 'agent', hue: ROLE_HUE[item.role] || 'var(--text-faint)', title: model || item.role || 'agent' };
  const resumed = !!(pt && pt.kind === 'resume');
  const wrap = (stCls, headTags, inner) => {
    if (!inStream) {
      return html`<div class=${cx('th-card-out', stCls)}>
        ${headTags ? html`<div class="th-card-out-head">${headTags}</div>` : null}
        ${inner}
      </div>`;
    }
    return html`<article class=${cx('th-msg', 'is-output', 'th-card-out', stCls)}>
      <${Gutter} speaker=${sp} />
      <div class="th-body">
        <div class="th-msg-head">
          <span class="sb-who" style=${'--sb-hue: ' + (sp.person ? 'var(--person)' : sp.hue)}>${sp.person ? sp.name.toLowerCase() : sp.name}</span>
          ${resumed ? html`<span class="th-tag" title=${pt.afterYield && pt.afterYield.length ? 'Resumed after ' + pt.afterYield.join(', ') : 'Resumed after yield'}>resumed</span>` : null}
          ${headTags}
          ${finishTs ? html`<span class="th-faint th-out-time">${fmtClock(finishTs)}</span>` : null}
        </div>
        ${inner}
      </div>
    </article>`;
  };
  if (st === 'done') {
    const text = out ? (out.kind === 'turn' ? (out.turn.report && out.turn.report.summary) : out.text) : item.result;
    const foot = human
      ? [finishTs ? fmtClock(finishTs) : '', out && out.author ? 'answered by ' + out.author : '', rid, nextTarget(task, item, ctx)]
      : [finishTs ? fmtClock(finishTs) : '', model, plural(turns, 'turn'), pt && pt.secs !== null ? pt.secs + 's' : '', cost,
        item.yields > 0 ? plural(item.yields, 'yield') : '', sid ? html`<${CopySid} sid=${sid} ctx=${ctx} />` : '', rid, nextTarget(task, item, ctx)];
    return wrap('is-done', html`<${FormTags} item=${item} />`, html`
      ${text ? html`<div class="th-text" dangerouslySetInnerHTML=${raw(lead(text))}></div>` : html`<div class="th-faint">Done.</div>`}
      <${FormValues} item=${item} />${files_}<${Foot} parts=${foot} />`);
  }
  if (st === 'blocked') {
    const b = pt && pt.blocked;
    const reason = (b && (b.reason || b.summary)) || item.result || '';
    return wrap('is-blocked', null, html`
      <div class="th-q is-blocked"><b>Blocked</b> · <span dangerouslySetInnerHTML=${raw(renderInline(String(reason)))}></span></div>
      ${pt && pt.failure ? html`<${Failure} t=${pt} />` : null}${files_}
      <${Foot} parts=${[finishTs ? fmtClock(finishTs) : '', model, plural(turns, 'turn'), pt && pt.secs !== null ? pt.secs + 's' : '', cost,
        sid ? html`<${CopySid} sid=${sid} ctx=${ctx} />` : '', rid]} />`);
  }
  if (st === 'running') {
    const run = thread.turns[thread.turns.length - 1] || null;
    return html`<${RunningOut} t=${run} item=${item} ctx=${ctx} inStream=${inStream} sp=${sp} />`;
  }
  if (open && hasForm) {
    return wrap('is-open', null, html`<${HumanCard} task=${task} item=${item} thread=${thread} ctx=${ctx} inThread=${true} hideGoal=${true} />`);
  }
  if (open || item.waits_for) {
    const approval = item.waits_for === 'approval';
    return wrap('is-waiting', null, html`<div class="th-faint">${approval ? 'Waiting for your approval…' : 'Waiting for your answer…'}</div>`);
  }
  if (item.state === 'dropped') {
    return wrap('is-dropped', null, html`<div class="th-faint">Dropped</div>`);
  }
  return wrap('is-waiting', null, html`<div class="th-faint">${st === 'waiting' || (item.after || []).length && st === 'planned' ? 'Waiting for dependencies…' : 'Waiting to start…'}</div>`);
}

// The thread root (docs/design/work-item-ui-unification.md §4.1): header + goal matching the main timeline's
// visual language (no boxed BRIEF chrome); when there is no subthread (`includeOutput`), output sits right below.
function ItemFullCard({ task, item, thread, ctx, includeOutput = true }) {
  const human = item.role === 'human';
  const st = item.state === 'done' ? 'done' : storyState(item);
  const tone = STATE_TONE[st] || '';
  const inp = inputOf(item);
  const card = thread.card || {};
  const asker = human ? askerOf(task, item) : null;
  const who = human ? (item.state === 'done' ? (asker.role || item.added_by || 'agent') + ' asked' : (asker.role || item.added_by || 'agent') + ' asks you') : item.role || 'agent';
  const hue = ROLE_HUE[human ? asker.role : item.role] || 'var(--text-faint)';
  const after = item.after || [];
  const decl = [];
  if (after.length) decl.push(html`<span key="after">after ${after.map((k, i) => html`<${Fragment} key=${k}>${i ? ', ' : ''}<a class="th-after" href=${'#' + encodeURIComponent(task.id) + '/' + encodeURIComponent(k)}>${k}</a><//>`)}</span>`);
  if (item.template) decl.push(html`<span key="template">template ${item.template}</span>`);
  if (item.added_at) decl.push(html`<span key="added" title=${fmtFull(item.added_at)}>${fmtClock(item.added_at)}</span>`);
  return html`<section class=${cx('th-card', 'is-' + st)} data-card-item=${item.key}>
    <header class="th-card-head">
      <div class="th-head-row">
        <i class=${cx('th-mark', tone && 'is-' + tone)} aria-hidden="true">${st === 'running' ? html`<${Icon} name="dots" />` : ITEM_MARK[st] || '○'}</i>
        <span class="sb-who" style=${'--sb-hue: ' + hue}>${who}</span>
        <b class="th-title">${inp.first}</b>
        ${item.group ? html`<span class="sb-who" title="Feature group">${item.group}</span>` : null}
      </div>
      ${decl.length ? html`<div class="th-card-decl th-faint">${decl.map((d, i) => html`<${Fragment} key=${i}>${i ? ' · ' : ''}${d}<//>`)}</div>` : null}
    </header>
    <${Nest} task=${task} item=${item} />
    ${inp.body || inp.success || inp.locked.length ? html`<${Brief} inp=${inp} itemKey=${item.key} taskId=${task.id} done=${st === 'done'} />` : null}
    ${includeOutput && (card.priorAttempts || []).length ? html`<div class="th-priors">${card.priorAttempts.map((t) => html`<${PriorAttempt} key=${t.n} t=${t} itemKey=${item.key} taskId=${task.id} />`)}</div>` : null}
    ${st !== 'done' && !human && item.state !== 'dropped' ? html`<${FormSchema} item=${item} />` : null}
    ${includeOutput ? html`<${ItemOutput} task=${task} item=${item} thread=${thread} ctx=${ctx} inStream=${false} />` : null}
  </section>`;
}

function RunningOut({ t, item, ctx, inStream, sp }) {
  useTick(1000);
  const w = t && t.ts ? workingLine(t.ts, Date.now() / 1000) : { text: 'working…' };
  const note = t && t.notes && t.notes.length ? t.notes[t.notes.length - 1] : null;
  const inner = html`
    <div class="th-wait"><${Icon} name="dots" /> <span class="th-faint">${w.text}</span></div>
    ${note ? html`<div class="th-text th-faint" dangerouslySetInnerHTML=${raw(renderInline(String(note.summary || '')))}></div>` : null}
    <${Foot} parts=${[t && t.model, t ? 'turn ' + t.n : '', t && t.sid ? html`<${CopySid} sid=${t.sid} ctx=${ctx} />` : '']} />`;
  if (!inStream) return html`<div class="th-card-out is-running">${inner}</div>`;
  return html`<article class="th-msg is-output th-card-out is-running">
    <${Gutter} speaker=${sp} />
    <div class="th-body">
      <div class="th-msg-head"><span class="sb-who" style=${'--sb-hue: ' + sp.hue}>${sp.name}</span></div>
      ${inner}
    </div>
  </article>`;
}

// Subthread view: for N=0 (no children/replies), one clean root + output. Once a thread has yielded child
// items or discussion, the top holds Header + goal and `.th-convo` renders the entire conversation in strict
// chronological order using one flat Slack `.th-msg` grammar: yielded children, the initiator's resumed Output,
// human replies, and agent comments.
export function ItemView({ task, item, thread, composerReason, ctx }) {
  const keys = itemsOf(task).map((i) => i.key);
  const n = thread.messageCount;
  const blocks = thread.discussionBlocks;
  const hasThread = blocks.length > 0;
  const story = blocks.some((b) => b.kind === 'child') ? storyItems(task) : null;
  const card = thread.card || {};
  let timeline = blocks;
  if (hasThread) {
    const customYields = (card.yieldTurns || []).filter((t) => {
      const s = String((t.yieldRec && t.yieldRec.summary) || '').trim();
      return s && !/^\S+\s+yields\s+/.test(s);
    }).map((t) => ({ kind: 'yield', seq: (t.yieldRec && t.yieldRec.seq) || (t.start && t.start.seq) || 0, turn: t }));
    timeline = (card.priorAttempts || []).map((t) => ({ kind: 'prior', seq: (t.start && t.start.seq) || 0, turn: t }))
      .concat(customYields)
      .concat(blocks)
      .concat([{ kind: 'output', seq: card.outputSeq != null ? card.outputSeq : Number.MAX_SAFE_INTEGER }]);
    timeline = timeline.map((b, i) => Object.assign({}, b, { _ti: i }))
      .sort((a, b) => ((a.seq || 0) - (b.seq || 0)) || (a._ti - b._ti));
  }
  return html`<div class="th-view" key=${task.id + '/' + item.key}>
    <${ItemFullCard} task=${task} item=${item} thread=${thread} ctx=${ctx} includeOutput=${!hasThread} />
    <div class="th-convo">
      ${n > 0 ? html`<${ReplyCount} n=${n} />` : null}
      ${timeline.map((b, bi) => html`<${Fragment} key=${b.kind + ':' + (b.kind === 'child' ? b.item.key : b.kind === 'output' ? 'out' : b.kind === 'prior' ? 'p' + b.turn.n : b.kind === 'yield' ? 'y' + b.turn.n : b.e ? b.e.id : b.turn ? b.turn.n : b.c ? b.c.id : bi)}>${(() => {
        if (b.kind === 'prior') return html`<div class="th-priors"><${PriorAttempt} t=${b.turn} itemKey=${item.key} taskId=${task.id} /></div>`;
        if (b.kind === 'yield') return html`<div class="th-sys">${(item.role || 'agent') + ' · ' + b.turn.yieldRec.summary}</div>`;
        if (b.kind === 'output') return html`<${ItemOutput} task=${task} item=${item} thread=${thread} ctx=${ctx} inStream=${true} />`;
        if (b.kind === 'child') {
          const blk = story && story.byKey[b.item.key];
          if (!blk) return null;
          return html`<${ChildMessage} task=${task} item=${b.item} blk=${blk} ctx=${ctx} />`;
        }
        if (b.kind === 'session') return html`<div key=${'s' + b.turn.n} class="th-sys" title=${b.turn.sid}>${b.label}</div>`;
        if (b.kind === 'turn') return html`<${Turn} key=${'t' + b.turn.n} t=${b.turn} folded=${b.folded} itemKey=${item.key} taskId=${task.id} ctx=${ctx} />`;
        if (b.kind === 'comment') return html`<${Comment} key=${'c' + b.c.id} c=${b.c} keys=${keys} ctx=${ctx} />`;
        if (b.kind === 'ask') return html`<${Ask} key=${b.e.id} b=${b} keys=${keys} itemKey=${item.key} ctx=${ctx} />`;
        if (b.kind === 'resolved') return html`<${Resolved} key=${b.e.id} b=${b} keys=${keys} />`;
        if (b.kind === 'reply') return html`<${Reply} key=${b.e.id} r=${b} item=${item} keys=${keys} />`;
        if (b.kind === 'exhausted') return html`<div key=${b.e.id} class="th-sys is-warn" title=${b.e.reason || ''}>restarts ran out · the item waits for your reply</div>`;
        if (b.kind === 'event') return html`<div key=${b.e.id} class="th-sys">${b.label}${b.text ? ' · ' + b.text.split('\n')[0] : ''}</div>`;
        return html`<${Record} key=${b.e.id} e=${b.e} />`;
      })()}<//>`)}
      ${composerReason ? html`<div class="th-sys">${composerReason}</div>` : null}
    </div>
  </div>`;
}

// The crumb gives the start of the title, cut after a whole word (the thread shows it in full)
function crumbTitle(title, max = 32) {
  const t = String(title || '');
  if (t.length <= max) return t;
  const cut = t.slice(0, max + 1), at = cut.lastIndexOf(' ');
  return (at > 12 ? cut.slice(0, at) : t.slice(0, max)).replace(/[\s,;:.\-–—]+$/, '') + '…';
}

// " / Item title    ← Back to timeline  Esc" after the task title in the center bar: no "Tasks /", no t<n>
export function ItemCrumb({ title, onBack }) {
  return html`<span class="th-crumb-sep">/</span><b class="th-crumb-item truncate" title=${title}>${crumbTitle(title)}</b>
    <button type="button" class="th-back" onClick=${onBack} title="Back to the timeline (Esc)">← Back to timeline <span class="kbd">Esc</span></button>`;
}

