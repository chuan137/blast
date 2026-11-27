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
import { FileLinks, RefChips } from './file-link.js';
import { Constraints } from './chrome.js';
import { HumanCard } from './question-card.js';
import { Message } from './blocks.js';
import { StoryBlock } from './story.js';
import {
  ROLE_HUE, ITEM_MARK, renderLead, renderRich, cleanLead, entryFiles, fmtClock, fmtFull, plural,
  pendingLabel, OUTCOME_WORD, renderReplyText, turnHeadline, itemsOf, renderInline,
  formTone, speakerModel, isMessageBlock, askerOf, askerProcessing, workingLine, storyState, hasCard, cardOpen, cardModel, humanAnswerParts,
  storyItems, renderStoryBlock, replies as replyLabel, summaryText, summaryTitle, summaryPoints, entriesOf, lastOf,
  isThreadRoot, threadRootRole, threadStoryState, threadTakeaway,
} from './lib/index.js';

const raw = (markup) => ({ __html: markup });
const cx = (...parts) => parts.filter(Boolean).join(' ');
const lead = (s) => renderLead(cleanLead(String(s || '').trim()));
const STATE_TONE = { blocked: 'amber', you: 'amber', running: 'blue', done: 'green' };

// A step's diff: one click opens it in the Changes tab (the one diff view, app/changes.js)
function DiffLink({ git, item, ctx }) {
  if (!git || !git.diff_ref || !(git.files || []).length || !item) return null;
  return html`<button type="button" class="msg-diff" data-diff=${item} title="Open this diff in the Changes tab"
    onClick=${() => ctx.openDiff(item)}>± ${plural(git.files.length, 'file')} · <span class="dv-a">+${git.added || 0}</span> <span class="dv-d">−${git.deleted || 0}</span></button>`;
}

function Failure({ t }) {
  const f = t.failure;
  return html`<div class="msg-fail">
    <div class="msg-fail-h"><b>${f.outcome}</b>${f.subtype ? html` · <span class="mono">${f.subtype}</span>` : null}
      ${t.resumeFailed ? html` · no session could be resumed and no agent started` : null}</div>
    ${t.resumeFailed ? html`<div class="msg-fail-hint">Start fresh opens a new session with your reply.</div>` : null}
  </div>`;
}

function turnMeta(t) {
  const m = [];
  if (t.model) m.push(t.model);
  if (t.secs !== null) m.push(t.secs + 's');
  if (t.cost !== null) m.push('$' + t.cost.toFixed(3));
  return m.join(' · ');
}

const normText = (s) => String(s || '').toLowerCase().replace(/[\s*_`:.\u2013\u2014\u2026-]+/g, ' ').trim();
// A record's summary as a headline and a body, the headline never said twice: a first point that repeats it is dropped.
function outcomeOf(summary) {
  const title = cleanLead(summaryTitle(summary));
  let pts = summaryPoints(summary);
  const nt = normText(title);
  if (pts.length && nt && (normText(pts[0]).startsWith(nt) || nt.startsWith(normText(pts[0])))) pts = pts.slice(1);
  const md = pts.map((p) => (p.charAt(0) === '>' ? p : '- ' + p)).join('\n');
  const body = md ? renderRich(md) : '';
  return { title, titleHtml: title ? renderInline(title) : '', bodyHtml: body };
}

function Turn({ t, folded, itemKey, taskId, ctx }) {
  const key = 'turn:' + taskId + ':' + itemKey + ':' + t.n;
  const stored = expand.get(key);
  const open = stored !== undefined ? stored : !folded;
  const sp = speakerModel({ author: t.role || t.author });
  const word = t.failure && t.outcome === t.failure.outcome ? t.failure.outcome : OUTCOME_WORD[t.outcome] || t.outcome;
  const kindTag = t.kind === 'reply' ? 'reply turn' : t.kind === 'restart' ? 'restart' : '';
  if (!open) {
    const model = { speaker: sp, compact: true, cls: 'is-folded', time: fmtClock(t.ts), chips: [{ label: 'turn ' + t.n + ' · ' + word }],
      headExtra: html`<span class="msg-fold-pv">${turnHeadline(t)}</span>`,
      attrs: { 'data-turn': t.n, role: 'button', tabindex: 0, title: 'Show this turn', onClick: () => expand.set(key, true),
        onKeyDown: (e) => { if (e.key === 'Enter') expand.set(key, true); } } };
    return html`<${Message} model=${model} ctx=${ctx} />`;
  }
  const rep = t.report, files = rep ? entryFiles(rep).map(ctx.fileModel) : [];
  const note = t.outcome === 'running' && t.notes.length ? t.notes[t.notes.length - 1] : null;
  const out = rep ? outcomeOf(rep.summary) : null;
  const hasAttach = files.length || (t.git && (t.git.files || []).length);
  const model = {
    speaker: sp, time: fmtClock(t.ts), timeTitle: fmtFull(t.ts), cls: cx('is-turn', t.outcome === 'running' && 'is-running'),
    attrs: { 'data-turn': t.n, title: t.sid ? 'session ' + t.sid : null },
    chips: [{ label: 'turn ' + t.n + (kindTag ? ' · ' + kindTag : '') }],
    badge: t.outcome === 'running' ? { label: html`<${Icon} name="dots" /> working`, cls: 'is-running' } : null,
    headExtra: folded ? html`<button type="button" class="msg-fold-btn" title="Fold this turn" onClick=${() => expand.set(key, false)}>▾</button>` : null,
    title: out && out.title ? { html: out.titleHtml } : null,
    bodyHtml: out ? out.bodyHtml : '',
    body: html`${t.blocked ? html`<div class="msg-text is-full msg-blocked"><b>Blocked</b> · <span dangerouslySetInnerHTML=${raw(renderRich(summaryText(t.blocked.summary)))}></span></div>` : null}
      ${t.failure ? html`<${Failure} t=${t} />` : null}
      ${note ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(renderInline(summaryTitle(note.summary)))}></div>` : null}
      ${t.outcome === 'ran' && !t.failure ? html`<div class="msg-muted">The run ended without a report.</div>` : null}`,
    attach: hasAttach ? html`<div class="msg-attach"><${FileLinks} files=${files} cls="msg-files" ctx=${ctx} /><${DiffLink} git=${t.git} item=${itemKey} ctx=${ctx} /></div>` : null,
    stats: turnMeta(t) || null,
    tools: t.sid ? [{ icon: 'copy', title: 'Copy session: ' + t.sid, act: 'session', onClick: () => ctx.copyText(t.sid) }] : null,
  };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

function Reply({ r, item, keys, ctx }) {
  const sp = speakerModel({ ...r.e, action: 'HUMAN_REPLY' });
  const pend = item.role === 'human' ? '' : pendingLabel(r, item);
  const chips = [];
  if (r.fresh) chips.push({ label: 'start fresh', cls: 'is-tag' });
  if (r.reject) chips.push({ label: 'rejected', cls: 'is-amber' });
  if (pend) chips.push({ label: pend, cls: 'is-blue' });
  const model = { speaker: sp, time: fmtClock(r.e.timestamp), timeTitle: fmtFull(r.e.timestamp), cls: 'is-reply', attrs: { 'data-reply': r.e.id }, chips,
    body: html`${r.parts.map((p, i) => p.kind === 'quote'
      ? html`<div key=${i} class="msg-quote">${p.src ? html`<span class="src">${p.src}</span>` : null}${p.text}</div>`
      : html`<div key=${i} class="msg-text is-full" dangerouslySetInnerHTML=${raw(renderReplyText(p.text, keys))}></div>`)}` };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

// The agent's answer to a person's reply: a comment like the person's (author, time), the conclusion it proposes
// under it. While its turn runs: one quiet line with a counter. Failed: one muted line.
function Comment({ c, keys, ctx }) {
  useTick(c.running ? 1000 : 3600000);
  const sp = speakerModel({ author: c.author });
  if (c.running) {
    const w = workingLine(c.startTs, Date.now() / 1000);
    const model = { speaker: sp, compact: true, cls: 'is-comment-run', attrs: { 'data-comment': c.id },
      headExtra: html`<span class="msg-time">${w.text}${w.hint ? ' · ' + w.hint : ''}</span>` };
    return html`<${Message} model=${model} ctx=${ctx} />`;
  }
  if (c.failure) {
    const f = c.failure, why = [f.outcome, f.subtype, f.reason].filter(Boolean).join(' · ');
    return html`<div class="msg-sys is-fail" data-comment=${c.id} title=${why}>
      <span>${c.resumeFailed ? 'agent session lost' : 'agent failed'}</span>
      <span class="msg-sys-why">${c.resumeFailed ? 'no session could be resumed' : f.reason || f.outcome}</span>
      ${c.latest && c.resumeFailed ? html`<button type="button" class="msg-sys-btn" data-act="fresh" onClick=${ctx.focusComposer}
        title="Write your reply below and press Start fresh: it opens a new session">Start fresh</button>` : null}
      ${c.latest && !c.resumeFailed ? html`<button type="button" class="msg-sys-btn" data-act="retry_comment" onClick=${() => ctx.retryComment()}
        title="Run the agent's answer again">Retry</button>` : null}
    </div>`;
  }
  const model = { speaker: sp, time: fmtClock(c.ts), timeTitle: fmtFull(c.ts), cls: 'is-comment', attrs: { 'data-comment': c.id, title: c.sid ? 'session ' + c.sid : null },
    bodyHtml: renderReplyText(c.text, keys),
    quoteHtml: c.resolution ? '<b class="msg-quote-l">Proposed conclusion</b> ' + renderReplyText(c.resolution, keys) : '' };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

// Slack's divider above a thread's replies: "4 replies" and a rule
function ReplyCount({ n }) {
  return html`<div class="msg-divider"><span>${replyLabel(n)}</span></div>`;
}

function Record({ e, ctx }) {
  const sp = speakerModel(e);
  const model = { speaker: sp, time: fmtClock(e.timestamp), timeTitle: fmtFull(e.timestamp), chips: [{ label: String(e.action || '').toLowerCase() }],
    bodyHtml: lead(summaryText(e.summary)) };
  return html`<${Message} model=${model} ctx=${ctx} />`;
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

// The declared input of the item (docs/design/work-item-forms.md §4), as a task declares it too: its title, goal,
// constraints and source refs, then the creator-locked form fields.
function inputOf(item) {
  const values = (item.form && item.form.values) || {};
  const isLocked = (f) => (f.locked !== undefined ? !!f.locked : f.fill === 'creator');
  const locked = ((item.form && item.form.fields) || []).filter((f) => isLocked(f) && f.fill !== 'person')
    .map((f) => ({ name: f.label || f.name, value: f.value !== undefined && f.value !== null && f.value !== '' ? f.value : values[f.name] }))
    .filter((f) => !(f.value === undefined || f.value === null || f.value === '' || (Array.isArray(f.value) && !f.value.length)));
  return { first: String(item.title || item.key).trim(), body: String(item.goal || '').trim(),
    constraints: (item.constraints || []).map((c) => String(c).trim()).filter(Boolean),
    refs: (item.refs || []).filter((r) => r && typeof r === 'object' && r.value), locked };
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

// Short outcome values as chips (a quiet row below the body, above attachments); long text as structured sections.
function FormTags({ item }) {
  const { short } = formRows(item);
  if (!short.length) return null;
  return html`<div class="msg-tags">${short.map(([k, v]) => html`<span key=${k} class=${cx('msg-chip', formTone(k, v) && 'is-' + formTone(k, v))} data-field=${k}>${k}: ${v}</span>`)}</div>`;
}
function FormValues({ item }) {
  const { long } = formRows(item);
  if (!long.length) return null;
  return html`<div class="th-card-fields">
    ${long.map(([k, v]) => html`<div key=${k} class="th-card-sec" data-field=${k}>
      <div class="th-card-k">${k}</div>
      <div class="th-card-v msg-text is-full" dangerouslySetInnerHTML=${raw(renderRich(v))}></div>
    </div>`)}
  </div>`;
}

// Read-only settled Q&A for a `role: human` form item in its subthread: renders each question's prompt, background,
// and ONLY the selected option(s) (with option note / recommended badge, or custom `other` text) or non-choice answer,
// plus any explicit user note.
function HumanAnswers({ fields, noteText }) {
  if (!fields || !fields.length) return null;
  const multiQ = fields.length > 1;
  const renderAnswer = (f) => {
    if (f.type === 'choice') {
      const picked = Array.isArray(f.value) ? f.value : f.value !== undefined && f.value !== null && f.value !== '' ? [f.value] : [];
      const opts = f.options || [];
      const chosenOpts = opts.filter((o) => picked.indexOf(o) >= 0);
      const notes = f.option_notes || {};
      const offList = picked.filter((x) => opts.indexOf(x) < 0);
      if (!chosenOpts.length && !offList.length) return html`<div class="msg-muted">No answer</div>`;
      return html`<div class="th-qa-opts">
        ${chosenOpts.map((o) => html`<div key=${o} class="th-qa-opt is-picked">
          <span class="th-qa-mark is-picked" aria-hidden="true">✓</span>
          <span class="qc-ot">
            <span class="qc-oh">
              <span class="qc-ov">${o}</span>
              ${f.recommended === o ? html`<span class="qc-rec">recommended</span>` : null}
            </span>
            ${notes[o] ? html`<span class="qc-note" dangerouslySetInnerHTML=${raw(renderInline(notes[o]))}></span>` : null}
          </span>
        </div>`)}
        ${offList.map((val) => html`<div key=${'other:' + val} class="th-qa-opt is-picked is-other">
          <span class="th-qa-mark is-picked" aria-hidden="true">✓</span>
          <span class="qc-ot">
            <span class="qc-oh">
              <span class="qc-ov">${val}</span>
              <span class="th-qa-chosen">other</span>
            </span>
          </span>
        </div>`)}
      </div>`;
    }
    const empty = f.value === undefined || f.value === null || f.value === '' || (Array.isArray(f.value) && !f.value.length);
    if (empty) return html`<div class="msg-muted">No answer</div>`;
    const val = showVal(f.value);
    const isLong = f.type === 'text' && (val.length > 40 || val.indexOf('\n') >= 0);
    return html`<div class="th-qa-ans">
      <span class="th-qa-mark is-picked" aria-hidden="true">✓</span>
      ${isLong
        ? html`<div class="th-qa-ans-v msg-text is-full" dangerouslySetInnerHTML=${raw(renderRich(val))}></div>`
        : html`<div class="th-qa-ans-v">${val}</div>`}
    </div>`;
  };
  return html`<div class="th-qa">
    ${fields.map((f, idx) => html`<div key=${f.name} class=${cx('th-qa-item', multiQ && 'is-step')} data-field=${f.name} data-type=${f.type}>
      <div class="th-qa-q">
        ${multiQ ? html`<span class="qc-step">${idx + 1}</span>` : null}
        <span class="th-qa-l" dangerouslySetInnerHTML=${raw(renderInline(f.label || f.name))}></span>
      </div>
      ${f.background ? html`<div class="qc-bg rich" data-bg=${f.name} dangerouslySetInnerHTML=${raw(renderRich(f.background))}></div>` : null}
      ${renderAnswer(f)}
    </div>`)}
    ${noteText ? html`<div class="th-qa-note">
      <div class="th-qa-note-l">Note</div>
      <div class="msg-text is-full" dangerouslySetInnerHTML=${raw(lead(noteText))}></div>
    </div>` : null}
  </div>`;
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
      <span class="msg-muted">turn ${t.n} · ${word} · ${fmtClock(t.ts)}</span>
      ${turnHeadline(t) ? html`<span class="th-fold-pv">— ${turnHeadline(t)}</span>` : null}
    </div>
    ${open ? html`<div class="th-prior-body">
      ${e ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(lead(summaryText(e.summary)))}></div>` : null}
      ${t.failure ? html`<${Failure} t=${t} />` : null}
      ${!e && !t.failure ? html`<div class="msg-muted">The run ended without a report.</div>` : null}
    </div>` : null}
  </div>`;
}

// Inline operational facts for `.msg-head .msg-stats` (shown on hover, matching the main timeline).
function statParts(parts) {
  const ps = parts.filter(Boolean);
  return ps.length ? ps.map((p, i) => html`<${Fragment} key=${i}>${i ? ' · ' : ''}${p}<//>`) : null;
}

// The declared goal body directly under the title (same plain style as the main timeline; no boxed BRIEF chrome).
// File refs live in the right inspector's Input card; non-file refs (URLs, records) stay here if present.
// A long goal of a finished item folds quietly with an inline toggle so the eye lands on the thread/output.
function Brief({ inp, itemKey, taskId, done, ctx }) {
  const inlineRefs = (inp.refs || []).filter((r) => r && r.type !== 'file');
  const len = (inp.body || '').length + inp.constraints.join('').length;
  const long = len > 320 || (inp.body || '').split('\n').length > 4;
  const key = 'brief:' + taskId + ':' + itemKey;
  const stored = expand.get(key);
  const folded = done && long && !stored;
  return html`<div class=${cx('th-card-in', folded && 'is-folded')}>
    <div class="th-card-in-body">
    ${inp.body ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(renderRich(cleanLead(inp.body)))}></div>` : null}
    ${inp.constraints.length ? html`<div class="th-card-cons"><span class="th-card-k">Constraints</span>
      <ol class="goal-constraints"><${Constraints} list=${inp.constraints} /></ol></div>` : null}
    ${inlineRefs.length ? html`<div class="th-card-refs"><span class="th-card-k">Refs</span><${RefChips} refs=${inlineRefs} ctx=${ctx} /></div>` : null}
    ${inp.locked.map((f) => {
      const v = showVal(f.value);
      return v.length <= 60 && v.indexOf('\n') < 0
        ? html`<div key=${f.name} class="th-card-kv"><span class="th-card-k">${f.name}</span><span class="th-card-v" dangerouslySetInnerHTML=${raw(renderInline(v))}></span></div>`
        : html`<div key=${f.name} class="th-card-sec"><div class="th-card-k">${f.name}</div><div class="th-card-v msg-text is-full" dangerouslySetInnerHTML=${raw(renderRich(v))}></div></div>`;
    })}
    </div>
    ${done && long ? html`<button type="button" class="th-fold-btn" title=${folded ? 'Show the full goal' : 'Fold the goal'} onClick=${() => expand.set(key, !stored)}>${folded ? '▸ show more' : '▾ show less'}</button>` : null}
  </div>`;
}

// A yielded child work item: the same row as in the main thread (story.js), found by its data-child key.
function ChildMessage({ task, item, blk, ctx }) {
  const m = renderStoryBlock(task, blk).model;
  const human = item.role === 'human';
  const model = { ...m, attrs: { 'data-child': item.key }, cls: cx('is-child', human && 'is-human') };
  return html`<${StoryBlock} model=${model} ctx=${ctx} />`;
}

// The item's output / resolution. With no Deliverable yet (`!inStream`: a waiting/dropped status) it sits inside
// `ItemFullCard`; once there is one (`inStream`, including an open `HumanCard` not currently in discussion) it
// renders as its own `.msg.is-output` row — right below the Brief when N=0, or at the bottom of `.th-convo` after
// pre-output discussion / yielded children, styled with the item's `--hue` bar. It is never one of the thread's replies.
function ItemOutput({ task, item, thread, ctx, inStream }) {
  const human = item.role === 'human';
  const card = thread.card || {}, pt = card.primaryTurn, out = card.output;
  // the primary turn's own outcome wins over the item's state: a reply reopens the item (ready/running) without
  // un-doing turn 1's output
  const st = pt && pt.report ? 'done' : pt && pt.blocked ? 'blocked'
    : item.state === 'done' ? 'done' : storyState(item);
  const hasForm = hasCard(item), open = human && item.state !== 'done' && item.state !== 'dropped';
  const asker = human ? askerOf(task, item) : null;
  const askerHue = human ? ((asker && asker.role && ROLE_HUE[asker.role]) || 'var(--accent-amber)') : (ROLE_HUE[item.role] || 'var(--text-faint)');
  const rep = pt && pt.report;
  const files = rep ? entryFiles(rep).map(ctx.fileModel) : out && out.e ? entryFiles(out.e).map(ctx.fileModel) : [];
  const git = (pt && pt.git) || item.git;
  const sid = pt ? pt.sid : '';
  const rid = (rep && rep.id) || (out && out.e && out.e.id) || '';
  const finishTs = open ? (item.added_at || 0) : pt && pt.finish && pt.finish.timestamp ? pt.finish.timestamp : (out && out.e && out.e.timestamp) || (rep && rep.timestamp) || 0;
  const model = pt && pt.model;
  const turns = item.turns || thread.turns.length;
  const cost = typeof item.cost_usd === 'number' && item.cost_usd > 0 ? '$' + item.cost_usd.toFixed(3) : pt && pt.cost !== null && pt.cost !== undefined ? '$' + pt.cost.toFixed(3) : '';
  const files_ = files.length || (git && (git.files || []).length) ? html`<div class="msg-attach">
    <${FileLinks} files=${files} cls="msg-files" ctx=${ctx} /><${DiffLink} git=${git} item=${item.key} ctx=${ctx} /></div>` : null;
  const sp = human && open
    ? { person: false, name: (asker && asker.role) || item.added_by || 'agent', hue: askerHue, title: (asker && asker.role) || item.added_by || 'agent' }
    : human
    ? { person: true, name: out && out.author && !/^human$/i.test(out.author) ? out.author : 'You', title: (out && out.author) || 'human' }
    : { person: false, name: item.role || 'agent', hue: ROLE_HUE[item.role] || 'var(--text-faint)', title: model || item.role || 'agent' };
  const wrap = (stCls, headTags, inner, stats, chips) => {
    if (!inStream) {
      return html`<div class=${cx('msg-out', stCls)}>
        ${headTags ? html`<div class="msg-out-head">${headTags}</div>` : null}
        ${inner}
      </div>`;
    }
    const model = { speaker: sp.person ? { ...sp, name: sp.name } : sp, cls: cx('is-output', stCls),
      style: human ? '--out-hue: ' + askerHue : '',
      chips: chips || null,
      time: finishTs ? fmtClock(finishTs) : '', timeTitle: finishTs ? fmtFull(finishTs) : '',
      stats: stats || null,
      headExtra: headTags, body: inner,
      tools: sid ? [{ icon: 'copy', title: 'Copy session: ' + sid, act: 'session', onClick: () => ctx.copyText(sid) }] : null };
    return html`<${Message} model=${model} ctx=${ctx} />`;
  };
  if (st === 'done') {
    const sum = out && out.kind === 'turn' && out.turn.report ? out.turn.report.summary : null;
    const oc = sum ? outcomeOf(sum) : null;
    const text = oc ? '' : out ? (out.kind === 'turn' ? '' : out.text) : item.result;
    const proc = human ? askerProcessing(task, item) : '';
    const stats = statParts(human
      ? [out && out.author ? (card.declined || item.declined ? 'declined by ' : 'answered by ') + out.author : '']
      : [model, pt && pt.secs !== null ? pt.secs + 's' : '', cost, turns > 1 ? plural(turns, 'turn') : '']);
    const repForQa = (out && out.e) || (text ? { summary: { title: text }, declined: !!item.declined } : item.declined ? { declined: true } : null);
    const qa = human ? humanAnswerParts(item, repForQa) : null;
    if (qa && qa.declined) {
      const noteText = qa.autoSummary ? '' : String(text || '').trim();
      return wrap('is-done is-declined', null, html`
        <div class="th-qa-declined" data-declined="1">
          <span class="msg-qa-chip is-declined"><i class="msg-qa-no" aria-hidden="true">✕</i><b class="msg-qa-v">Declined</b></span>
          ${noteText ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(lead(noteText))}></div>` : null}
        </div>${files_}
        ${proc ? html`<div class="msg-wait is-processing" data-processing="1"><${Icon} name="dots" /> <span>${proc}</span></div>` : null}`, stats);
    }
    const cm = human && hasForm ? cardModel(item) : null;
    if (cm && cm.fields.length) {
      const noteText = qa && qa.autoSummary ? '' : String(text || '').trim();
      return wrap('is-done', null, html`
        <${HumanAnswers} fields=${cm.fields} noteText=${noteText} />${files_}
        ${proc ? html`<div class="msg-wait is-processing" data-processing="1"><${Icon} name="dots" /> <span>${proc}</span></div>` : null}`, stats);
    }
    return wrap('is-done', null, html`
      ${oc && oc.title ? html`<div class="msg-title" dangerouslySetInnerHTML=${raw(oc.titleHtml)}></div>` : null}
      ${oc && oc.bodyHtml ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(oc.bodyHtml)}></div>` : null}
      ${text ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(lead(text))}></div>` : !oc || !oc.title ? html`<div class="msg-muted">Done.</div>` : null}
      <${FormValues} item=${item} /><${FormTags} item=${item} />${files_}
      ${proc ? html`<div class="msg-wait is-processing" data-processing="1"><${Icon} name="dots" /> <span>${proc}</span></div>` : null}`, stats);
  }
  if (st === 'blocked') {
    // the BLOCKED of this turn, else the item's last BLOCKED (the harness writes it outside a run turn
    // when retries ran out), else the title alone
    const b = (pt && pt.blocked) || lastOf(entriesOf(task).filter((e) => e.item === item.key), 'BLOCKED');
    const reason = (b && summaryText(b.summary)) || item.result || '';
    const stats = statParts([model, pt && pt.secs !== null ? pt.secs + 's' : '', cost, turns > 1 ? plural(turns, 'turn') : '']);
    return wrap('is-blocked', null, html`
      <div class="msg-text is-full msg-blocked"><b>Blocked</b> · <span dangerouslySetInnerHTML=${raw(renderRich(String(reason)))}></span></div>
      ${pt && pt.failure ? html`<${Failure} t=${pt} />` : null}${files_}`, stats);
  }
  if (st === 'running') {
    const run = pt || null;
    return html`<${RunningOut} t=${run} item=${item} ctx=${ctx} inStream=${inStream} sp=${sp} />`;
  }
  if (open && hasForm) {
    return wrap('is-open', null, html`<${HumanCard} task=${task} item=${item} thread=${thread} ctx=${ctx} inThread=${true} hideGoal=${true} />`, null, [{ label: 'asks you', cls: 'is-ask' }]);
  }
  if (open || item.waits_for) {
    return wrap('is-waiting', null, html`<div class="msg-muted">Waiting for your answer…</div>`);
  }
  if (item.state === 'dropped') {
    return wrap('is-dropped', null, html`<div class="msg-muted">Dropped</div>`);
  }
  return wrap('is-waiting', null, html`<div class="msg-muted">${item.state === 'staged' ? 'Staged · waiting for upstream step…' : st === 'waiting' || (item.after || []).length && st === 'planned' ? 'Waiting for dependencies…' : 'Waiting to start…'}</div>`);
}

// The thread root (docs/design/work-item-ui-unification.md §4.1): header + goal matching the main timeline's
// visual language (no boxed BRIEF chrome); when there is no subthread (`includeOutput`), output sits right below.
// A thread root's own line under its card: the latest settled takeaway of its steps (or the close note), its
// rolled-up diff — never a synthetic output of its own; its steps are its thread.
function ThreadOutcome({ task, item, st, ctx }) {
  const close = st === 'done' ? lastOf(entriesOf(task).filter((e) => e.item === item.key), 'REPORT') : null;
  const take = close || threadTakeaway(task, item);
  const title = take ? cleanLead(summaryTitle(take.summary)) : '';
  const g = item.thread_git;
  const diff = g && (g.files || []).length ? html`<button type="button" class="msg-diff" title="Open the task diff in the Changes tab"
    onClick=${() => ctx.openDiff('')}>± ${plural(g.files.length, 'file')} · <span class="dv-a">+${g.added || 0}</span> <span class="dv-d">−${g.deleted || 0}</span></button>` : null;
  if (!title && !diff) return null;
  return html`<div class=${cx('msg-out', 'is-thread', st === 'done' ? 'is-done' : '')}>
    ${title ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(lead(title))}></div>` : null}
    ${diff ? html`<div class="msg-attach">${diff}</div>` : null}
  </div>`;
}

function ItemFullCard({ task, item, thread, ctx, includeOutput = true, onShowCard = null }) {
  const human = item.role === 'human';
  const root = isThreadRoot(item);   // role-less: speaks for its creator (the planner) and reads as its thread
  const st = item.state === 'done' ? 'done' : root ? threadStoryState(task, item) : storyState(item);
  const tone = STATE_TONE[st] || '';
  const inp = inputOf(item);
  const card = thread.card || {};
  const asker = human ? askerOf(task, item) : null;
  const by = root ? threadRootRole(task, item) : item.role;
  const hue = human ? ((asker && asker.role && ROLE_HUE[asker.role]) || 'var(--accent-amber)') : (ROLE_HUE[by] || 'var(--text-faint)');
  const after = item.after || [];
  const decl = [];
  if (after.length) decl.push(html`<span key="after">after ${after.map((k, i) => html`<${Fragment} key=${k}>${i ? ', ' : ''}<a class="th-after" href=${'#' + encodeURIComponent(task.id) + '/' + encodeURIComponent(k)}>${k}</a><//>`)}</span>`);
  if (item.template) decl.push(html`<span key="template">template ${item.template}</span>`);
  const speaker = { person: false, name: human ? (asker.role || item.added_by || 'agent') : by || 'agent', hue, title: by || 'agent' };
  const badge = st === 'done' || st === 'running' || (human && st === 'you') ? null : { label: ITEM_MARK[st] || '○', cls: 'is-' + st, title: st };
  const chips = [];
  if (human) chips.push({ label: item.state === 'done' ? 'asked' : 'asks you', cls: 'is-ask' });
  if (item.group) chips.push({ label: item.group, tip: 'Feature group' });
  const model = {
    speaker, cls: cx('is-root', 'st-' + st), attrs: { 'data-card-item': item.key }, time: item.added_at ? fmtClock(item.added_at) : '',
    timeTitle: item.added_at ? fmtFull(item.added_at) : '', badge, chips,
    headExtra: decl.length ? html`<span class="msg-decl">${decl.map((d, i) => html`<${Fragment} key=${i}>${i ? ' · ' : ''}${d}<//>`)}</span>` : null,
    title: { text: inp.first },
    body: html`<${Nest} task=${task} item=${item} />
      ${inp.body || inp.constraints.length || (inp.refs || []).some((r) => r && r.type !== 'file') || inp.locked.length ? html`<${Brief} inp=${inp} itemKey=${item.key} taskId=${task.id} done=${st === 'done'} ctx=${ctx} />` : null}
      ${root ? html`<${ThreadOutcome} task=${task} item=${item} st=${st} ctx=${ctx} />` : null}
      ${!root && includeOutput && (card.priorAttempts || []).length ? html`<div class="msg-priors">${card.priorAttempts.map((t) => html`<${PriorAttempt} key=${t.n} t=${t} itemKey=${item.key} taskId=${task.id} />`)}</div>` : null}
      ${!root && includeOutput ? html`<${ItemOutput} task=${task} item=${item} thread=${thread} ctx=${ctx} inStream=${false} />` : null}
      ${onShowCard ? html`<div class="msg-out is-discussing"><span class="msg-muted">Discussing in thread…</span> <button type="button" class="msg-sys-btn" data-act="show-card" onClick=${onShowCard}>Show question card</button></div>` : null}`,
  };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

function RunningOut({ t, item, ctx, inStream, sp }) {
  useTick(1000);
  const w = t && t.ts ? workingLine(t.ts, Date.now() / 1000) : { text: 'working…' };
  const note = t && t.notes && t.notes.length ? t.notes[t.notes.length - 1] : null;
  const inner = html`
    <div class="msg-wait"><${Icon} name="dots" /> <span class="msg-muted">${w.text}</span></div>
    ${note ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(renderInline(summaryTitle(note.summary)))}></div>` : null}`;
  if (!inStream) return html`<div class="msg-out is-running">${inner}</div>`;
  const stats = statParts([t && t.model, t ? 'turn ' + t.n : '']);
  const model = { speaker: sp, cls: 'is-output is-running', time: t && t.ts ? fmtClock(t.ts) : '', stats, body: inner,
    tools: t && t.sid ? [{ icon: 'copy', title: 'Copy session: ' + t.sid, act: 'session', onClick: () => ctx.copyText(t.sid) }] : null };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

// Subthread view: Brief, Deliverable, then the conversation (docs/design/work-item-ui-unification.md §4).
// - No Deliverable yet (planned / waiting / dropped, or a form-less human item) or a role-less thread root: the status
//   stays inline on the card (`includeOutput`). While a `human` form item's discussion is actively in flight (just
//   clicked `[Discuss]` or waiting on the agent's comment turn), the form card is hidden so conversation stays clear.
// - A Deliverable and nothing preceded it (`N = 0`): the card holds the Brief only, `.th-deliverable` right below it
//   holds folded prior attempts and `.msg.is-output` (including an open `HumanCard` before discussion), and `.th-convo`
//   the replies; later replies never move a settled agent output.
// - Yielded children before an agent output, or pre-answer discussion on a `human` form item: the card holds the Brief
//   only and `.th-convo` interleaves prior attempts, replies, children and `.msg.is-output` by `seq` — so once a
//   comment turn finishes on an open `human` item, its `HumanCard` sits at the bottom of `.th-convo` like a report.
// The output is never one of the `n` replies (`thread.messageCount`).
export function ItemView({ task, item, thread, composerReason, ctx }) {
  const keys = itemsOf(task).map((i) => i.key);
  const n = thread.messageCount;
  const blocks = thread.discussionBlocks;
  // a thread root never has an output of its own: its steps are its thread
  const root = isThreadRoot(item);
  const human = item.role === 'human';
  const openForm = human && cardOpen(item);
  const discussKey = 'discuss:' + task.id + ':' + item.key;
  const discussDraft = openForm && blocks.length === 0 && !!expand.get(discussKey);
  const hideOpenCard = openForm && (!!thread.commentInFlight || discussDraft);
  const isRunning = item.state !== 'done' && !root && storyState(item) === 'running';
  const hasDeliverable = !root && (!!thread.hasOwnOutput || isRunning || (openForm && !hideOpenCard));
  const card = thread.card || {};
  // a run still working on its first output, or an open question card after discussion: lands after everything already said
  const liveOutput = (isRunning && !thread.hasOwnOutput) || openForm;
  const outSeq = liveOutput ? Number.MAX_SAFE_INTEGER : card.outputSeq != null ? card.outputSeq : Number.MAX_SAFE_INTEGER;
  const hasPreOutputBlocks = hasDeliverable && (human
    ? blocks.some((b) => liveOutput || (b.seq || 0) < outSeq)
    : blocks.some((b) => b.kind === 'child' && (liveOutput || (b.seq || 0) < outSeq)));
  const story = blocks.some((b) => b.kind === 'child') ? storyItems(task) : null;
  const priors = card.priorAttempts || [];
  let timeline = blocks;
  if (hasPreOutputBlocks) {
    const key = (b) => (b.kind === 'reply' && b.queued ? Math.max(b.seq || 0, outSeq + 0.5) : (b.seq || 0));
    timeline = priors.map((t) => ({ kind: 'prior', seq: (t.start && t.start.seq) || 0, turn: t }))
      .concat(blocks)
      .concat([{ kind: 'output', seq: outSeq }]);
    timeline = timeline.map((b, i) => Object.assign({}, b, { _ti: i }))
      .sort((a, b) => (key(a) - key(b)) || (a._ti - b._ti));
  }
  const deliverable = hasDeliverable && !hasPreOutputBlocks ? html`<div class="th-deliverable">
      ${priors.length ? html`<div class="msg-priors">${priors.map((t) => html`<${PriorAttempt} key=${t.n} t=${t} itemKey=${item.key} taskId=${task.id} />`)}</div>` : null}
      <${ItemOutput} task=${task} item=${item} thread=${thread} ctx=${ctx} inStream=${true} />
    </div>` : null;
  return html`<div class="th-view" key=${task.id + '/' + item.key}>
    <${ItemFullCard} task=${task} item=${item} thread=${thread} ctx=${ctx} includeOutput=${!hasDeliverable && !hideOpenCard}
      onShowCard=${discussDraft ? () => expand.delete(discussKey) : null} />
    ${deliverable}
    <div class="th-convo">
      ${n > 0 ? html`<${ReplyCount} n=${n} />` : null}
      ${timeline.map((b, bi) => html`<${Fragment} key=${b.kind + ':' + (b.kind === 'child' ? b.item.key : b.kind === 'output' ? 'out' : b.kind === 'prior' ? 'p' + b.turn.n : b.e ? b.e.id : b.turn ? b.turn.n : b.c ? b.c.id : bi)}>${(() => {
        if (b.kind === 'prior') return html`<div class="msg-priors"><${PriorAttempt} t=${b.turn} itemKey=${item.key} taskId=${task.id} /></div>`;
        if (b.kind === 'output') return html`<${ItemOutput} task=${task} item=${item} thread=${thread} ctx=${ctx} inStream=${true} />`;
        if (b.kind === 'child') {
          const blk = story && story.byKey[b.item.key];
          if (!blk) return null;
          return html`<${ChildMessage} task=${task} item=${b.item} blk=${blk} ctx=${ctx} />`;
        }
        if (b.kind === 'session') return html`<div key=${'s' + b.turn.n} class="msg-divider" title=${b.turn.sid}>${b.label}</div>`;
        if (b.kind === 'turn') return html`<${Turn} key=${'t' + b.turn.n} t=${b.turn} folded=${b.folded} itemKey=${item.key} taskId=${task.id} ctx=${ctx} />`;
        if (b.kind === 'comment') return html`<${Comment} key=${'c' + b.c.id} c=${b.c} keys=${keys} ctx=${ctx} />`;
        if (b.kind === 'reply') return html`<${Reply} key=${b.e.id} r=${b} item=${item} keys=${keys} ctx=${ctx} />`;
        if (b.kind === 'exhausted') return html`<div key=${b.e.id} class="msg-divider is-warn" title=${summaryText(b.e.summary)}>restarts ran out · ${summaryTitle(b.e.summary) || 'the item is blocked'}${item.role === 'planner' ? ' · Retry or drop it' : ' · the item waits for your reply'}</div>`;
        if (b.kind === 'event') return html`<div key=${b.e.id} class="msg-divider"><span>${b.label}${b.text ? ' · ' + b.text.split('\n')[0] : ''}</span></div>`;
        return html`<${Record} key=${b.e.id} e=${b.e} ctx=${ctx} />`;
      })()}<//>`)}
      ${composerReason ? html`<div class="msg-divider">${composerReason}</div>` : null}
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

