// The thread view of one item (docs/design/item-threads.md, Dashboard): its header, its brief, and its
// thread — turns (older ones folded to one line), replies with their quotes, a divider per session,
// failed runs with their outcome and output. The page docks the composer under it.
//
// props: { task, item, thread (lib/thread.js itemThread), header (itemHeader), composerReason, ctx }
// ctx: { openFile(key), fileModel(f), copyText(text) }
import { Fragment } from 'preact';
import { html } from './html.js';
import { expand } from './store.js';
import { useTick } from './hooks.js';
import { Icon } from './icons.js';
import { FileLinks } from './file-link.js';
import { HumanCard } from './question-card.js';
import { SpeakerMark, SpeakerName } from './blocks.js';
import {
  ROLE_HUE, ITEM_MARK, renderLead, cleanLead, entryFiles, fmtClock, fmtFull, plural,
  briefText, pendingLabel, questionStatus, OUTCOME_WORD, renderReplyText, turnHeadline, itemsOf, renderInline,
  speakerModel, isMessageBlock, replyCount, askerOf, questionAuthor, entriesOf, workingLine,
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

export function ItemHeader({ header: h, brief, onCopy, question }) {
  const tone = STATE_TONE[h.state] || '';
  return html`<header class=${cx('th-head', question && 'is-question')}>
    <div class="th-head-row">
      <i class=${cx('th-mark', tone && 'is-' + tone)} aria-hidden="true">${h.state === 'running' ? html`<${Icon} name="dots" />` : ITEM_MARK[h.state] || '○'}</i>
      ${question ? html`<b class="th-title">Question</b>` : html`<b class="th-title">${h.title}</b>`}
      ${question ? null : html`<span class="sb-who" style=${'--sb-hue: ' + (ROLE_HUE[h.role] || 'var(--text-faint)')}>${h.role}</span>`}
      ${!question && h.group ? html`<span class="sb-who" title="Feature group">${h.group}</span>` : null}
      <span class=${cx('th-state', tone && 'is-' + tone)}>${h.label}</span>
      <span class="th-meta">${question ? '' : h.meta}${h.command ? html` <button type="button" class="th-copy" title=${'Copy: ' + h.command}
        onClick=${() => onCopy(h.command)}>copy</button>` : null}</span>
    </div>
    ${brief ? html`<div class="th-brief"><span class="th-brief-l">Brief</span><span dangerouslySetInnerHTML=${raw(renderInline(brief.text))}></span>
      ${brief.author ? html`<span class="th-faint"> — ${brief.author}${brief.ts ? ', ' + fmtClock(brief.ts) : ''}</span>` : null}</div>` : null}
  </header>`;
}

function Changes({ git, ctx }) {
  if (!git || !(git.files || []).length) return null;
  const label = html`▸ Changes · ${plural(git.files.length, 'file')} <span class="ch-add">+${git.added || 0}</span> <span class="ch-del">−${git.deleted || 0}</span>`;
  return git.diff_ref
    ? html`<button type="button" class="th-changes" title=${'Open ' + git.diff_ref} onClick=${() => ctx.openFile(git.diff_ref)}>${label}</button>`
    : html`<span class="th-changes">${label}</span>`;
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
        <${FileLinks} files=${files} cls="th-file-links" ctx=${ctx} /><${Changes} git=${t.git} ctx=${ctx} /></div>` : null}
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
function Ask({ b, keys, ctx }) {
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
        <${FileLinks} files=${files} cls="th-file-links" ctx=${ctx} /><${Changes} git=${t && b.git} ctx=${ctx} /></div>` : null}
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

// Slack's line under a thread's first message: "4 replies" and a rule
function ReplyCount({ n }) {
  return html`<div class="th-count"><span>${n + (n === 1 ? ' reply' : ' replies')}</span></div>`;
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

// A question's thread opens with the question itself: the asking agent's message "@you …" (the director item
// that raised it, else the author of the message it hangs under), as on the main thread.
function Question({ task, item }) {
  const ask = askerOf(task, item);
  const parent = item.under ? entriesOf(task).find((e) => e.id === item.under) : null;
  const sp = speakerModel({ author: questionAuthor(item, ask, parent) });
  const p = item.payload, more = typeof p === 'string' ? p : p && typeof p === 'object' ? p.target || p.prompt || '' : '';
  return html`<article class="th-msg is-question">
    <${Gutter} speaker=${sp} />
    <div class="th-body">
      <div class="th-msg-head"><${SpeakerName} speaker=${sp} /><span class="th-faint">question${item.added_at ? ' · ' + fmtClock(item.added_at) : ''}</span></div>
      <div class="th-text"><span class="mention">@you</span> ${item.title || item.key}</div>
      ${more ? html`<div class="th-text th-sub" dangerouslySetInnerHTML=${raw(lead(more))}></div>` : null}
    </div>
  </article>`;
}

function QuestionStatus({ item, thread, task }) {
  const st = questionStatus(item, thread, task);
  return st ? html`<div class=${cx('th-status', 'is-' + st.tone)}>${st.text}</div>` : null;
}

// Where the item sits (work-item-forms.md §3.1): the container it is inside, and the items a container holds,
// each a link to its thread. Folded by default only when it holds more than a few.
function Nest({ task, item }) {
  const all = itemsOf(task);
  const parent = item.parent ? all.find((i) => i.key === item.parent) : null;
  const kids = all.filter((i) => i.parent === item.key);
  if (!parent && !kids.length) return null;
  const link = (i) => html`<a key=${i.key} class=${cx('th-nest-i', 'is-' + i.state)} href=${'#' + encodeURIComponent(task.id) + '/' + encodeURIComponent(i.key)}>${i.title || i.key}</a>`;
  return html`<div class="th-nest" data-nest=${item.key}>
    ${parent ? html`<span class="th-nest-l">Inside</span> ${link(parent)}` : null}
    ${kids.length ? html`<details class="th-nest-kids" open=${kids.length <= 5}><summary>${plural(kids.length, 'item')} inside</summary>${kids.map(link)}</details>` : null}
  </div>`;
}

export function ItemView({ task, item, thread, header, composerReason, dockStatus, ctx }) {
  const keys = itemsOf(task).map((i) => i.key);
  const question = item.role === 'human';
  // A thread root (the item waits for a person, or did) is a conversation: its result, what it asks, the
  // replies. The crumb above already names it, so it has no header; its brief shows only while nothing else
  // says what the item is (it has a target and nothing ran or reported yet).
  const root = thread.isRoot && !question;
  const brief = question ? null : briefText(item, thread.brief);
  const p = item.payload, hasTarget = !!(typeof p === 'string' ? p : p && (p.target || p.prompt || p.success));
  const n = replyCount(thread, question);
  const first = question ? -1 : thread.blocks.findIndex(isMessageBlock);   // the divider follows the first message
  const said = thread.blocks.some((b) => b.kind === 'turn' || b.kind === 'ask' || (b.e && b.e.action === 'REPORT'));
  return html`<div class="th-view" key=${task.id + '/' + item.key}>
    <${Nest} task=${task} item=${item} />
    ${question || root ? null : html`<${ItemHeader} header=${header} brief=${brief} onCopy=${ctx.copyText} />`}
    ${root && hasTarget && !said ? html`<div class="th-brief is-alone"><span class="th-brief-l">Brief</span><span dangerouslySetInnerHTML=${raw(renderInline(brief.text))}></span></div>` : null}
    <div class="th-convo">
      ${question ? html`<${Question} task=${task} item=${item} />` : null}
      ${question && n ? html`<${ReplyCount} n=${n} />` : null}
      ${thread.blocks.length || question ? null : html`<div class="th-empty">Nothing has run yet${item.state === 'waiting' ? ': the item waits for its dependencies' : ''}.</div>`}
      ${thread.blocks.map((b, bi) => html`<${Fragment} key=${b.kind + ':' + (b.e ? b.e.id : b.turn ? b.turn.n : b.c ? b.c.id : bi)}>${(() => {
        if (b.kind === 'session') return html`<div key=${'s' + b.turn.n} class="th-sys" title=${b.turn.sid}>${b.label}</div>`;
        if (b.kind === 'turn') return html`<${Turn} key=${'t' + b.turn.n} t=${b.turn} folded=${b.folded} itemKey=${item.key} taskId=${task.id} ctx=${ctx} />`;
        if (b.kind === 'comment') return html`<${Comment} key=${'c' + b.c.id} c=${b.c} keys=${keys} ctx=${ctx} />`;
        if (b.kind === 'ask') return html`<${Ask} key=${b.e.id} b=${b} keys=${keys} ctx=${ctx} />`;
        if (b.kind === 'resolved') return html`<${Resolved} key=${b.e.id} b=${b} keys=${keys} />`;
        if (b.kind === 'reply') return html`<${Reply} key=${b.e.id} r=${b} item=${item} keys=${keys} />`;
        if (b.kind === 'exhausted') return html`<div key=${b.e.id} class="th-sys is-warn" title=${b.e.reason || ''}>restarts ran out · the item waits for your reply</div>`;
        if (b.kind === 'event') return html`<div key=${b.e.id} class="th-sys">${b.label}${b.text ? ' · ' + b.text.split('\n')[0] : ''}</div>`;
        return html`<${Record} key=${b.e.id} e=${b.e} />`;
      })()}${bi === first && n ? html`<${ReplyCount} n=${n} />` : null}<//>`)}
      ${item.role === 'human' && item.form ? html`<${HumanCard} task=${task} item=${item} thread=${thread} ctx=${ctx} />` : null}
      ${composerReason ? html`<div class="th-sys">${composerReason}</div>` : null}
      ${thread.isRoot && !dockStatus ? html`<${QuestionStatus} item=${item} thread=${thread} task=${task} />` : null}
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

