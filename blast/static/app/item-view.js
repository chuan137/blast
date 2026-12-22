import { Topic, withHistory } from './topic.js';
import { markedIds, postBookmark, leadTurns } from './bookmarks.js';
import { PolicyCard } from './policy-card.js';
import { policyRequests } from './lib/inbox.js';
// The thread view of one item (docs/design/work-item-ui-unification.md §4): the item as one card (ItemFullCard),
// then the cards of its branch — runs, replies, the agent's comments, questions. The page docks the composer under it.
//
// props: { task, item, thread (lib/thread.js itemThread of the item), composerReason, ctx }
// ctx: { openFile(key), openDiff(item), fileModel(f), copyText(text), replyTo(item), retryComment(item),
//   selectCard({ itemKey, turn, id }) }; selected: the id of the card the right panel is showing
import { Fragment } from 'preact';
import { useState, useRef, useEffect } from 'preact/hooks';
import { html } from './html.js';
import { expand } from './store.js';
import { useTick } from './hooks.js';
import { Icon } from './icons.js';
import { DiffPill } from './story.js';
import { CardAttachments, promptParts, InputPrompt, InputForm, OutputForm } from './item-io.js';
import { Message, runTools, RunProgress } from './blocks.js';
import { statusChips } from './field-value.js';
import { CostStack, RunBadges, healthOf } from './run-health.js';
import {
  ROLE_HUE, ITEM_MARK, renderLead, renderRich, cleanLead, outputAttachments, fmtClock, fmtFull, plural,
  pendingLabel, OUTCOME_WORD, renderReplyText, turnHeadline, itemsOf, renderInline, branchThread, personDrop,
  headline, speakerModel, askerOf, workingLine, storyState, displayItemState, hasCard, cardOpen, generatedSummary, itemIO, itemHeadline, groupHeadline,
  messages as messageLabel, summaryText, summaryTitle, entriesOf, lastOf,
  composerModel, branchRoles, containerSpeaker, isThreadRoot, threadStoryState, threadDiff, threadTakeaway, turnResumeCommand,
  fieldRows, reportFieldRows, isDirector,
} from './lib/index.js';

const raw = (markup) => ({ __html: markup });
const cx = (...parts) => parts.filter(Boolean).join(' ');
const lead = (s) => renderLead(cleanLead(String(s || '').trim()));
const STATE_TONE = { blocked: 'amber', you: 'amber', running: 'blue', done: 'green' };

// A no-change turn can carry both the previous patch and the cumulative item diff.
function diffLink(git, item, ctx, turn) {
  if (!git || (turn && git.turn_files === 0)) return null;
  if (turn && git.turn_diff_ref) {
    const diff = { item, turn, files: git.turn_files ? plural(git.turn_files, 'file') : 'Files' };
    return html`<${DiffPill} diff=${diff} title="Open this turn’s diff" onOpen=${() => ctx.openFile(git.turn_diff_ref)} />`;
  }
  if (!git.diff_ref || !git.files?.length || !item) return null;
  const diff = { item, files: plural(git.files.length, 'file'), added: git.added || 0, deleted: git.deleted || 0 };
  return html`<${DiffPill} diff=${diff} onOpen=${ctx.openDiff} />`;
}

function Failure({ t }) {
  const f = t.failure;
  const reason = f.reason && f.reason.toLowerCase() !== f.outcome.toLowerCase() ? f.reason : '';
  const subtype = f.subtype && f.subtype !== f.outcome && f.subtype !== reason ? f.subtype : '';
  const code = t.finish?.data?.returncode;
  return html`<div class="msg-fail">
    ${reason ? html`<div class="msg-fail-reason">${reason}</div>` : null}
    ${subtype ? html`<div class="msg-fail-h mono">${subtype}</div>` : null}
    ${t.resumeFailed ? html`<div class="msg-fail-hint">No session could be resumed and no agent started.</div>` : null}
    ${!reason && !subtype && !t.resumeFailed ? html`<div class="msg-fail-hint">No diagnostic message was recorded.</div>` : null}
    ${Number.isInteger(code) ? html`<div class="msg-fail-hint">Exit code ${code}</div>` : null}
    ${t.resumeFailed ? html`<div class="msg-fail-hint">Start fresh opens a new session with your reply.</div>` : null}
  </div>`;
}

function turnMeta(t) {
  const m = [];
  if (t.model) m.push(t.model);
  if (t.cost !== null) m.push('$' + t.cost.toFixed(3));
  if (t.secs !== null) m.push(t.secs + 's');
  return m.join(' · ');
}

// A record's summary as a main line and a body, the main line never said twice (lib/text.js `headline`).
function outcomeOf(summary) {
  const { title, points } = headline(summary);
  const md = points.map((p) => (p.charAt(0) === '>' ? p : '- ' + p)).join('\n');
  const body = md ? renderRich(md) : '';
  return { title, titleHtml: title ? renderInline(title) : '', bodyHtml: body };
}
const mainLine = (out) => (out && out.title ? { html: out.titleHtml } : null);
// The Blocked line of a card whose main line is the reason's title: the rest of the reason, if any
function BlockedNote({ html: body }) {
  return html`<div class="msg-text is-full msg-blocked"><b>受阻</b>${body ? html` · <span dangerouslySetInnerHTML=${raw(body)}></span>` : null}</div>`;
}

function turnTools(t, replyKey, ctx) {
  return runTools({ replyKey, sessionCmd: turnResumeCommand(t) }, ctx);
}

function TurnMessage({ t, model, ctx }) {
  const headExtra = html`${t ? html`<span class="msg-chip th-turn">第 ${t.n} 轮</span>` : null}${model.headExtra}`;
  return html`<${Message} ctx=${ctx} model=${{ ...model, headExtra }} />`;
}

// One settled (or failed) run as its own card; the failed attempts before it stay light, on top of it
function Turn({ card, roleLabel, health = null, open = false, label = null, attrs, ctx }) {
  const t = card.turn, item = card.item, itemKey = card.itemKey;
  const sp = { ...speakerModel({ author: t.role || t.author }), ...roleLabel };
  const rep = t.report;
  const out = rep ? outcomeOf(rep.summary) : null;
  const stop = t.blocked ? outcomeOf(t.blocked.summary) : null;
  const outputRows = reportFieldRows(item, rep);
  const git = t.git || (card.latest && !item.git?.turn_diff_ref ? item.git : null);
  const { files, refs } = outputAttachments(rep ? [rep] : [], outputRows, git);
  const model = {
    speaker: sp, statKey: itemKey, label, time: fmtClock(t.ts), timeTitle: fmtFull(t.ts), cls: cx('is-turn', 'is-output', t.blocked ? 'is-blocked' : rep && 'is-done'),
    attrs: { ...attrs, 'data-turn': t.n, title: t.sid ? 'session ' + t.sid : null },
    chips: statusChips(outputRows),
    headExtra: html`<${RunBadges} health=${health} />`,
    title: mainLine(stop || out),
    bodyHtml: out ? out.bodyHtml : '',
    body: html`
      ${stop ? html`<${BlockedNote} html=${stop.bodyHtml} />` : null}
      <${OutputForm} rows=${outputRows} ctx=${ctx} />
      ${t.failure ? html`<${Failure} t=${t} />` : null}
      ${t.outcome === 'ran' && !t.failure ? html`<div class="msg-muted">The run ended without a report.</div>` : null}`,
    attach: html`<${CardAttachments} rows=${outputRows} refs=${refs} files=${files.map(ctx.fileModel)}
      diff=${(card.latest || git?.turn_diff_ref) && diffLink(git, itemKey, ctx, t.n)} ctx=${ctx} />`,
    stats: turnMeta(t) || null,
    tools: turnTools(t, open ? itemKey : '', ctx),
  };
  return html`<${TurnMessage} t=${t} model=${model} ctx=${ctx} />`;
}

function Reply({ r, item, keys, label = null, of, attrs, ctx }) {
  const sp = speakerModel({ ...r.e, action: 'HUMAN_REPLY' });
  const pend = item.role === 'human' ? '' : pendingLabel(r, item);
  const chips = [];
  if (r.fresh) chips.push({ label: 'start fresh', cls: 'is-tag' });
  if (r.reject) chips.push({ label: 'rejected', cls: 'is-amber' });
  if (pend) chips.push({ label: pend, cls: 'is-blue' });
  const model = { speaker: sp, label, time: fmtClock(r.e.timestamp), timeTitle: fmtFull(r.e.timestamp), cls: 'is-reply', attrs: { ...attrs, 'data-reply': r.e.id }, chips, headExtra: of,
    body: html`${r.parts.map((p, i) => p.kind === 'quote'
      ? html`<div key=${i} class="msg-quote">${p.src ? html`<span class="src">${p.src}</span>` : null}${p.text}</div>`
      : html`<div key=${i} class="msg-text is-full" dangerouslySetInnerHTML=${raw(renderReplyText(p.text, keys))}></div>`)}` };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

// The agent's answer to a person's reply: a comment like the person's (author, time), the conclusion it proposes
// under it. While its turn runs: one quiet line with a counter. Failed: one muted line.
function Comment({ c, itemKey, keys, label = null, of, ofInline, attrs, ctx }) {
  useTick(c.running ? 1000 : 3600000);
  const sp = speakerModel({ author: c.author });
  if (c.running) {
    const w = workingLine(c.startTs, Date.now() / 1000);
    const model = { speaker: sp, compact: true, cls: 'is-comment-run is-running', attrs: { ...attrs, 'data-comment': c.id },
      headExtra: html`${ofInline || of}<span class="msg-time">${w.text}${w.hint ? ' · ' + w.hint : ''}</span>` };
    return html`<${Message} model=${model} ctx=${ctx} />`;
  }
  if (c.failure) {
    const f = c.failure, why = [f.outcome, f.subtype, f.reason].filter(Boolean).join(' · ');
    return html`<div class="msg-sys is-fail" ...${attrs} data-comment=${c.id} title=${why}>
      ${ofInline || of}
      <span>${c.resumeFailed ? 'agent session lost' : 'agent failed'}</span>
      <span class="msg-sys-why">${c.resumeFailed ? 'no session could be resumed' : f.reason || f.outcome}</span>
      ${c.latest && c.resumeFailed ? html`<button type="button" class="msg-sys-btn" data-act="fresh" onClick=${() => (ctx.replyTo ? ctx.replyTo(itemKey) : ctx.focusComposer())}
        title="Write your reply below and press Start fresh: it opens a new session">Start fresh</button>` : null}
      ${c.latest && !c.resumeFailed ? html`<button type="button" class="msg-sys-btn" data-act="retry_comment" onClick=${() => ctx.retryComment(itemKey)}
        title="Run the agent's answer again">Retry</button>` : null}
    </div>`;
  }
  const model = { speaker: sp, label, time: fmtClock(c.ts), timeTitle: fmtFull(c.ts), cls: 'is-comment', attrs: { ...attrs, 'data-comment': c.id, title: c.sid ? 'session ' + c.sid : null }, headExtra: of,
    bodyHtml: renderReplyText(c.text, keys),
    quoteHtml: c.resolution ? '<b class="msg-quote-l">Proposed conclusion</b> ' + renderReplyText(c.resolution, keys) : '' };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

// Gmail's divider above a thread's messages: "── 4 messages ──"
function ReplyCount({ n }) {
  return html`<div class="msg-divider"><span>${messageLabel(n)}</span></div>`;
}

function Record({ e, item, roleLabel, replyKey = '', label = null, attrs, ctx }) {
  const sp = { ...speakerModel(e), ...roleLabel };
  const out = outcomeOf(e.summary);
  const rows = e.form ? reportFieldRows(item, e) : [];
  const { files, refs } = outputAttachments([e], rows);
  const model = { speaker: sp, label, time: fmtClock(e.timestamp), timeTitle: fmtFull(e.timestamp),
    chips: [{ label: String(e.action || '').toLowerCase() }, ...statusChips(rows)], attrs, statKey: attrs['data-activity'] ? null : item.key,
    tools: runTools({ replyKey }, ctx),
    cls: cx(attrs['data-activity'] && 'is-activity', e.action === 'BLOCKED' && 'is-blocked'), title: mainLine(out), bodyHtml: out.bodyHtml };
  if (rows.length) model.body = html`<${OutputForm} rows=${rows} ctx=${ctx} />`;
  model.attach = html`<${CardAttachments} rows=${rows} refs=${refs} files=${files.map(ctx.fileModel)} ctx=${ctx} />`;
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

function PriorAttempt({ t, itemKey, task }) {
  const key = 'prior:' + task.id + ':' + itemKey + ':' + t.n;
  const open = !!expand.get(key);
  const word = t.failure && t.outcome === t.failure.outcome ? t.failure.outcome : OUTCOME_WORD[t.outcome] || t.outcome;
  const e = t.report || t.blocked;
  return html`<div class=${cx('th-prior', open && 'is-open')} data-prior=${t.n} data-turn=${t.n} data-card=${itemKey + ':' + t.n}>
    <button type="button" class="th-fold" aria-expanded=${open} title=${open ? 'Fold this attempt' : 'Show this attempt'} onClick=${() => expand.set(key, !open)}>
      <span class="th-chev">${open ? '▾' : '▸'}</span>
      <span class="msg-muted">第 ${t.n} 轮 · ${word} · ${fmtClock(t.ts)}</span>
      ${!t.failure && turnHeadline(t) ? html`<span class="th-fold-pv">— ${turnHeadline(t)}</span>` : null}
    </button>
    ${open ? html`<div class="th-prior-body">
      ${turnMeta(t) ? html`<div class="msg-muted">${turnMeta(t)}</div>` : null}
      ${e ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(lead(summaryText(e.summary)))}></div>` : null}
      <${RunBadges} health=${healthOf(task, t.id)} />
      ${t.failure ? html`<${Failure} t=${t} />` : null}
      ${!e && !t.failure ? html`<div class="msg-muted">The run ended without a report.</div>` : null}
    </div>` : null}
  </div>`;
}

function Priors({ turns, itemKey, task }) {
  if (!(turns || []).length) return null;
  return html`<div class="msg-priors">${turns.map((t) => html`<${PriorAttempt} key=${t.n} t=${t} itemKey=${itemKey} task=${task} />`)}</div>`;
}

// Inline operational facts for `.msg-head .msg-stats` (shown on hover, matching the main timeline).
function statParts(parts) {
  const ps = parts.filter(Boolean);
  return ps.length ? ps.map((p, i) => html`<${Fragment} key=${i}>${i ? ' · ' : ''}${p}<//>`) : null;
}

// The item's output / resolution. With no Deliverable yet (`!inStream`: a waiting/dropped status) it sits inside
// `ItemFullCard`; once there is one (`inStream`, including an open `HumanCard` not currently in discussion) it
// renders as its own `.msg.is-output` row — right below the Brief when nothing else is in the thread, or at its
// `outputSeq` place in `.th-convo`, styled with the item's `--hue` bar. It binds the latest turn (`card.primaryTurn`),
// so a rework turn's headline and form values come together; once settled it is one of the thread's N messages.
function ItemOutput({ task, item, thread, ctx, inStream, of = null, attrs = null, discussable = false, question = null }) {
  const human = item.role === 'human';
  const card = thread.card || {}, pt = card.primaryTurn, out = card.output;
  // the latest turn's own outcome wins over the item's state: a reply reopens the item (ready/running) without
  // un-doing that turn's output
  const st = pt && pt.report ? 'done' : pt && pt.blocked ? 'blocked'
    : item.state === 'done' ? 'done' : storyState(item);
  const hasForm = hasCard(item), open = human && item.state !== 'done' && item.state !== 'dropped';
  const asker = human ? askerOf(task, item) : null;
  const askerHue = human ? ((asker && asker.role && ROLE_HUE[asker.role]) || 'var(--accent-amber)') : (ROLE_HUE[item.role] || 'var(--text-faint)');
  const rep = pt && pt.report;
  const outputReport = rep || out && out.e;
  const outputRows = outputReport && outputReport.form ? reportFieldRows(item, outputReport) : fieldRows(item);
  const git = (pt && pt.git) || item.git;
  const finishTs = open ? (item.added_at || 0) : pt && pt.finish && pt.finish.timestamp ? pt.finish.timestamp : (out && out.e && out.e.timestamp) || (rep && rep.timestamp) || 0;
  const model = pt && pt.model;
  const turns = item.turns || thread.turns.length;
  const cost = typeof item.cost_usd === 'number' && item.cost_usd > 0 ? '$' + item.cost_usd.toFixed(3) : pt && pt.cost !== null && pt.cost !== undefined ? '$' + pt.cost.toFixed(3) : '';
  const { files, refs } = outputAttachments([outputReport || item.output || {}], outputRows, git);
  const attach = st === 'done' || st === 'blocked' ? html`<${CardAttachments} rows=${human ? [] : outputRows}
    refs=${refs} files=${files.map(ctx.fileModel)} diff=${diffLink(git, item.key, ctx)} ctx=${ctx} />` : null;
  const sp = human && open
    ? { person: false, name: (asker && asker.role) || item.added_by || 'agent', hue: askerHue, title: (asker && asker.role) || item.added_by || 'agent' }
    : human
    ? { person: true, name: out && out.author && !/^human$/i.test(out.author) ? (/^lead$/i.test(out.author) ? 'Lead 代答' : out.author) : 'You', title: (out && out.author) || 'human' }
    : { person: false, name: item.role || 'agent', hue: ROLE_HUE[item.role] || 'var(--text-faint)', title: model || item.role || 'agent' };
  // `question`: a yielded question's own title, the main line of its card in the stream
  const health = pt ? html`<${RunBadges} health=${healthOf(task, pt.id)} />` : null;
  const wrap = (stCls, headTags, inner, stats, chips, title) => {
    if (!inStream) {
      return html`<div class=${cx('msg-out', stCls)}>
        ${headTags ? html`<div class="msg-out-head">${headTags}</div>` : null}
        ${title ? html`<div class="msg-title" dangerouslySetInnerHTML=${raw(title.html)}></div>` : null}
        ${inner}${attach}
      </div>`;
    }
    const model = { speaker: sp.person ? { ...sp, name: sp.name } : sp, cls: cx('is-output', stCls),
      style: human ? '--out-hue: ' + askerHue : '',
      chips: chips || null,
      title: question ? { text: question } : title || null,
      time: finishTs ? fmtClock(finishTs) : '', timeTitle: finishTs ? fmtFull(finishTs) : '',
      stats: stats || null, statKey: item.key,
      attrs: { ...attrs, ...(pt ? { 'data-turn': pt.n } : null) },
      headExtra: html`${of}${headTags}${health}`, body: inner, attach,
      tools: turnTools(pt, task.run !== 'closed' ? item.key : '', ctx) };
    return html`<${TurnMessage} t=${pt} model=${model} ctx=${ctx} />`;
  };
  if (st === 'done') {
    const sum = out && out.kind === 'turn' && out.turn.report ? out.turn.report.summary
      : !human && out && out.e && summaryTitle(out.e.summary) ? out.e.summary : null;
    const oc = sum ? outcomeOf(sum) : null;
    const text = oc ? '' : out ? (out.kind === 'turn' ? '' : out.text) : item.output?.title || item.result;
    const stats = statParts(human
      ? [out && out.author ? (card.declined || item.declined ? 'declined by ' : 'answered by ') + out.author : '']
      : [model, cost, pt && pt.secs !== null ? pt.secs + 's' : '', turns > 1 ? plural(turns, 'turn') : '']);
    const declined = human && (card.declined || item.output?.declined || item.declined || outputReport?.declined);
    const noteText = generatedSummary(outputRows, text, declined) ? '' : String(text || '').trim();
    if (declined) {
      return wrap('is-done is-declined', null, html`
        <div class="th-qa-declined" data-declined="1">
          <span class="msg-qa-chip is-declined"><i class="msg-qa-no" aria-hidden="true">✕</i><b class="msg-qa-v">Declined</b></span>
          ${noteText ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(lead(noteText))}></div>` : null}
        </div>`, stats);
    }
    if (human && outputRows.length) {
      return wrap('is-done', null, html`
        <${OutputForm} answers rows=${outputRows} noteText=${noteText} ctx=${ctx} />`, stats);
    }
    return wrap('is-done', null, html`
      ${question && oc && oc.title ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(lead(oc.title))}></div>` : null}
      ${oc && oc.bodyHtml ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(oc.bodyHtml)}></div>` : null}
      ${text ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(lead(text))}></div>` : !oc || !oc.title ? html`<div class="msg-muted">Done.</div>` : null}
      ${!human ? html`<${OutputForm} rows=${outputRows} ctx=${ctx} />` : null}`, stats, !human ? statusChips(outputRows) : null, mainLine(oc));
  }
  if (st === 'blocked') {
    // the BLOCKED of this turn, else the item's last BLOCKED (the harness writes it outside a run turn
    // when retries ran out), else the title alone
    const b = (pt && pt.blocked) || lastOf(entriesOf(task).filter((e) => e.item === item.key), 'BLOCKED');
    const stop = b && summaryTitle(b.summary) ? outcomeOf(b.summary) : null;
    const reason = stop ? stop.bodyHtml : renderRich(String((b && summaryText(b.summary)) || item.result || ''));
    const stats = statParts([model, cost, pt && pt.secs !== null ? pt.secs + 's' : '', turns > 1 ? plural(turns, 'turn') : '']);
    return wrap('is-blocked', null, html`
      <${BlockedNote} html=${reason} />
      ${pt && pt.failure ? html`<${Failure} t=${pt} />` : null}`, stats, null, mainLine(stop));
  }
  if (st === 'running') {
    const run = pt || null;
    return html`<${RunningOut} t=${run} item=${item} ctx=${ctx} inStream=${inStream} sp=${sp} attrs=${attrs} />`;
  }
  if (open && hasForm) {
    // in the stream an open question is a card of its own (like the changes card): no avatar, name or chips, just
    // the question and its options; once answered it becomes an ordinary message (the `done` branch below)
    const form = html`<${OutputForm} mode="editable" task=${task} item=${item} thread=${thread} ctx=${ctx}
      inThread=${!discussable} hideGoal=${!inStream || !question} />`;
    if (inStream) {
      return html`<div class="qc-solo" ...${{ ...attrs, ...(pt ? { 'data-turn': pt.n } : null) }}>
        ${form}
        ${question ? html`<${InputForm} inlineRefs io=${itemIO(item)} ctx=${ctx} />` : null}</div>`;
    }
    return wrap('is-open', null, form, null, [{ label: 'asks you', cls: 'is-ask' }]);
  }
  if (open || item.waits_for) {
    return wrap('is-waiting', null, html`<div class="msg-muted">等待答复…</div>`);
  }
  if (item.state === 'dropped') {
    const drop = human ? personDrop(task, item.key) : null;
    const why = drop ? String(summaryText(drop.summary) || '').trim() : '';
    return wrap('is-dropped', null, drop ? html`<span class="msg-qa-chip is-declined" data-dropped="1"><i class="msg-qa-no" aria-hidden="true">✕</i><b class="msg-qa-v">已放弃</b>${why ? html`<span class="msg-qa-k">: ${why}</span>` : null}</span>`
      : html`<div class="msg-muted">已放弃</div>`);
  }
  return wrap('is-waiting', null, html`<div class="msg-muted">${item.queued ? '已排入下一轮…' : item.state === 'staged' ? (displayItemState(item) === 'waiting' ? '等待下一轮…' : '等待上游步骤…') : st === 'waiting' || (item.after || []).length && st === 'planned' ? '等待依赖完成…' : '等待启动…'}</div>`);
}

// The thread root (docs/design/work-item-ui-unification.md §4.1): header + goal matching the main timeline's
// visual language (no boxed BRIEF chrome); when there is no subthread (`includeOutput`), output sits right below.
// A role-less thread root's takeaway: the close note once done, else its steps' latest settled one.
function takeawayOf(task, item, st) {
  const close = st === 'done' ? lastOf(entriesOf(task).filter((e) => e.item === item.key), 'REPORT') : null;
  const take = close || threadTakeaway(task, item);
  const out = take ? outcomeOf(take.summary) : null;
  return out && out.title ? out : null;
}

function ItemFullCard({ task, item, thread, ctx, branch, includeOutput = true, onShowCard = null }) {
  const human = item.role === 'human';
  // A thread root is either a role-less container shell or a director-turn container (isDirectorContainer).
  // Role-less roots have no agent and no own output; director containers ran a real turn and keep their Deliverable.
  const root = isThreadRoot(item, task);
  const rolelessRoot = root && !item.role;   // old-style: no agent, reads as thread; director containers have item.role
  const st = item.state === 'done' ? 'done' : rolelessRoot ? threadStoryState(task, item) : storyState(item);
  const tone = STATE_TONE[st] || '';
  const inp = itemIO(item);
  const message = item.why?.kind === 'message';
  const card = thread.card || {};
  const asker = human ? askerOf(task, item) : null;
  const by = rolelessRoot ? '' : item.role;
  const hue = human ? ((asker && asker.role && ROLE_HUE[asker.role]) || 'var(--accent-amber)') : (ROLE_HUE[by] || 'var(--text-faint)');
  const after = item.after || [];
  const decl = [];
  if (after.length) decl.push(html`<span key="after">after ${after.map((k, i) => html`<${Fragment} key=${k}>${i ? ', ' : ''}<a class="th-after" href=${'#' + encodeURIComponent(task.id) + '/' + encodeURIComponent(k)}>${k}</a><//>`)}</span>`);
  if (item.template) decl.push(html`<span key="template">模板 ${item.template}</span>`);
  const speaker = rolelessRoot ? containerSpeaker(task, item, st) : { person: false, name: human ? (asker.role || item.added_by || 'agent') : by || 'agent', hue, title: by || 'agent' };
  const badge = st === 'done' || st === 'running' || (human && st === 'you') ? null : { label: ITEM_MARK[st] || '○', cls: 'is-' + st, title: st };
  const chips = [];
  if (human) chips.push({ label: item.state === 'done' ? 'asked' : 'asks you', cls: 'is-ask' });
  if (item.group) chips.push({ label: item.group, tip: 'Feature group' });
  if (!root && !human && includeOutput && st === 'done') chips.push(...statusChips(fieldRows(item)));
  const group = branch.steps.length > 0;
  const take = rolelessRoot && !group ? takeawayOf(task, item, st) : null;
  const prompt = promptParts(inp, !group && !take);
  const refs = message ? inp.refs.filter(r => r?.type !== 'record') : inp.refs;
  const diff = rolelessRoot && threadDiff(item);
  if (group) chips.push({ label: branch.steps.filter(s => s.state === 'done').length + '/' + branch.steps.length + ' done' });
  const model = {
    speaker, statKey: item.key, labelInHead: rolelessRoot, label: take ? { text: inp.headline, tip: inp.headline } : null, cls: cx('is-root', 'st-' + st), attrs: { 'data-card-item': item.key }, time: item.added_at ? fmtClock(item.added_at) : '',
    timeTitle: item.added_at ? fmtFull(item.added_at) : '', badge, chips,
    tools: runTools({ replyKey: task.run !== 'closed' && composerModel(task, item, null).visible ? item.key : '' }, ctx),
    headExtra: decl.length ? html`<span class="msg-decl">${decl.map((d, i) => html`<${Fragment} key=${i}>${i ? ' · ' : ''}${d}<//>`)}</span>` : null,
    title: group ? { text: groupHeadline(item, branch.steps) } : take ? { html: take.titleHtml } : { text: prompt.title },
    attach: html`<${CardAttachments} inputForm=${inp.inputForm} refs=${refs} ctx=${ctx}
      diff=${diff && html`<${DiffPill} diff=${diff} onOpen=${ctx.openDiff} />`} />`,
    body: html`<${InputPrompt} body=${prompt.body} foldKey=${'brief:' + task.id + ':' + item.key} done=${st === 'done'} />
      <${InputForm} io=${inp} message=${message} ctx=${ctx} />
      ${take?.bodyHtml ? html`<div class=${cx('msg-out', 'is-thread', st === 'done' && 'is-done')}>
        <div class="msg-text is-full" dangerouslySetInnerHTML=${raw(take.bodyHtml)}></div></div>` : null}
      ${!rolelessRoot && includeOutput ? html`<${ItemOutput} task=${task} item=${item} thread=${thread} ctx=${ctx} inStream=${false} />` : null}
      ${onShowCard ? html`<div class="msg-out is-discussing"><span class="msg-muted">Discussing in thread…</span> <button type="button" class="msg-sys-btn" data-act="show-card" onClick=${onShowCard}>Show question card</button></div>` : null}`,
  };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

function RunningOut({ t, item, open = false, ctx, inStream, sp, attrs = null }) {
  const inner = html`<${RunProgress} started=${t?.ts} summary=${t?.notes?.at(-1)?.summary} title=${itemHeadline(item)} />`;
  if (!inStream) return html`<div class="msg-out is-running">${inner}</div>`;
  const stats = t && t.model;
  const model = { speaker: sp, cls: 'is-output is-running', title: { text: itemHeadline(item) }, time: t && t.ts ? fmtClock(t.ts) : '', stats, body: inner,
    attrs: { ...attrs, ...(t ? { 'data-turn': t.n } : null) }, statKey: item.key,
    tools: turnTools(t, open ? item.key : '', ctx) };
  return html`<${TurnMessage} t=${t} model=${model} ctx=${ctx} />`;
}

// One card of the branch (lib/thread.js branchThread). A card of a step below the root names that step.
function BranchCard({ task, card, roleLabel, root, keys, selected, ctx }) {
  const { item, itemKey } = card;
  const child = itemKey !== root;
  const open = task.run !== 'closed';
  const label = itemHeadline(item);
  const canReply = open && composerModel(task, item, null).visible;
  const replyKey = canReply && item.role !== null ? itemKey : '';
  const ctxLabel = child ? { text: label, tip: label } : null;
  // `of`: inline step label for compact / divider rows; full cards take `label` and use @ in .msg-tools
  const of = child ? html`<span class="msg-context" title=${label}>${label}</span>` : null;
  const attrs = { 'data-card': card.id, 'data-activity': card.kind === 'routing' || null, ...(child ? { 'data-child': itemKey } : null), ...(selected ? { 'data-selected': 'true' } : null) };
  if (card.kind === 'routing') {
    if (card.full) return html`<${Record} e=${card.e} item=${item} roleLabel=${speakerModel({ author: item.role })} attrs=${attrs} ctx=${ctx} />`;
    return html`<div class="th-route" data-card=${card.id}>
      <span class="msg-context">${speakerModel({ author: item.role }).name}</span>
      ${summaryTitle(card.e.summary)}</div>`;
  }
  if (card.kind === 'turn') {
    const t = card.turn;
    const priors = html`<${Priors} turns=${card.priors} itemKey=${itemKey} task=${task} />`;
    if (t.report || t.blocked || t.finish) return html`${priors}<${Turn} card=${card} roleLabel=${roleLabel} health=${healthOf(task, t.id)} open=${!!replyKey} label=${ctxLabel} attrs=${attrs} ctx=${ctx} />`;
    const role = item.role || t.role || 'agent';
    const sp = { person: false, name: role, hue: ROLE_HUE[role] || 'var(--text-faint)', title: t.model || role, ...roleLabel };
    return html`${priors}<${RunningOut} t=${t} item=${item} open=${!!replyKey} ctx=${ctx} inStream=${true} sp=${sp} attrs=${attrs} />`;
  }
  if (card.kind === 'question') {
    const th = card.thread, open = cardOpen(item);
    const discussKey = 'discuss:' + task.id + ':' + itemKey;
    const draft = open && !card.discussed && !!expand.get(discussKey);
    if (open && (th.commentInFlight || draft)) {
      if (!child) return null;   // the root card says so
      const model = { speaker: speakerModel({ author: item.added_by || 'agent' }), compact: true, cls: 'is-output is-open', attrs,
        headExtra: html`${of}<span class="msg-muted">Discussing in thread…</span>
          ${draft ? html`<button type="button" class="msg-sys-btn" data-act="show-card" onClick=${() => expand.delete(discussKey)}>Show question card</button>` : null}` };
      return html`<${Message} model=${model} ctx=${ctx} />`;
    }
    return html`<${ItemOutput} task=${task} item=${item} thread=${th} ctx=${ctx} inStream=${true} of=${null} attrs=${attrs}
      discussable=${child} question=${child ? label : null} />`;
  }
  if (card.kind === 'reply') return html`<${Reply} r=${card.r} item=${item} keys=${keys} label=${ctxLabel} of=${null} attrs=${attrs} ctx=${ctx} />`;
  if (card.kind === 'comment') return html`<${Comment} c=${card.c} itemKey=${itemKey} keys=${keys} label=${ctxLabel} of=${null} ofInline=${of} attrs=${attrs} ctx=${ctx} />`;
  if (card.kind === 'record') return html`<${Record} e=${card.e} roleLabel=${roleLabel} item=${item} replyKey=${replyKey} label=${ctxLabel} attrs=${attrs} ctx=${ctx} />`;
  if (card.kind === 'exhausted') {
    return html`<div class="msg-divider is-warn" ...${attrs} title=${summaryText(card.e.summary)}>${of}restarts ran out · ${summaryTitle(card.e.summary) || 'the item is blocked'}${isDirector(item.role, task) ? ' · Retry or drop it' : ' · the item waits for your reply'}</div>`;
  }
  if (card.kind === 'event') {
    const b = card.b;
    return html`<div class="msg-divider" ...${attrs}>${of}<span>${b.label}${b.text ? ' · ' + b.text.split('\n')[0] : ''}</span></div>`;
  }
  // not started: the same two lines (who and how it stands, then the step's title); no message, never picked
  const role = item.role || 'step';
  const state = displayItemState(item);
  const model = { speaker: { person: false, name: role, hue: ROLE_HUE[role] || 'var(--text-faint)', title: role, ...roleLabel },
    statKey: itemKey, cls: cx('is-status', state === 'dropped' ? 'st-dropped' : 'st-planned', state === 'staged' && 'is-staged'),
    attrs: { ...attrs, 'data-status': state }, chips: [{ label: state, cls: 'is-tag' }],
    tools: runTools({ replyKey }, ctx),
    title: { text: label } };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

// The cards that stand for a round or an answer: picking one shows its Input / Output in the right panel
const PICKABLE = { turn: 1, reply: 1, comment: 1, question: 1, record: 1 };
// a click on one of these does its own job and picks nothing
const OWN_CLICK = 'a, button, input, textarea, select, label, summary, [role="button"], .qc, .th-prior, .msg-text.is-clamped';

// The review belongs to one item. Neither its note nor its attachment uses the chat draft.
function ReviewDecision({ item, ctx }) {
  const [mode, setMode] = useState('');
  const [collapsed, setCollapsed] = useState(false);
  const [note, setNote] = useState('');
  const [pin, setPin] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const panel = useRef(null);
  const human = item.review_state === 'human';
  const retry = mode === 'retry';
  const files = ctx.reviewFiles || [];
  const attachment = files.includes(pin) ? pin : '';
  useEffect(() => {
    if (!mode || collapsed) return;
    panel.current.querySelector(retry ? 'textarea' : '[data-act="cancel"]')?.focus();
    panel.current.scrollIntoView?.({ block: 'nearest' });
  }, [mode, collapsed]);
  const submit = async () => {
    if (busy || (retry && human && !note.trim())) return;
    setBusy(true);
    setError('');
    const ok = await ctx.reviewAction(item, mode, retry ? note.trim() : '', retry && attachment ? [attachment] : undefined);
    if (!ok) {
      setBusy(false);
      setError('提交失败，请检查工作项状态后再试。');
    }
  };
  return html`<section class="review-decision" ref=${panel} data-review=${item.key} aria-label=${item.key + ' 评审决定'}>
    <button class="review-heading" type="button" aria-expanded=${String(!collapsed)} disabled=${busy}
      onClick=${() => setCollapsed(!collapsed)}><strong>${human ? '待你决定' : '等待 Planner 处理'}</strong><code>${item.key}</code>
      <span>${collapsed ? '展开 ▾' : '收起 ▴'}</span>
    </button>
    ${!collapsed && html`<div class="review-body">
    <p>${mode === 'drop' ? '确认放弃此工作项？依赖它的后续工作也会被丢弃。'
      : item.review?.max_rounds ? '重试会清零尝试次数，重新开始最多 ' + item.review.max_rounds + ' 轮自动评审。'
      : '重试会重置尝试次数和评审轮次，按原配置继续执行。'}</p>
    ${retry ? html`<label>重试说明${human ? '（必填）' : '（可选）'}
      <textarea rows="3" required=${human} disabled=${busy} value=${note}
        onInput=${e => setNote(e.currentTarget.value)} placeholder="这次需要修改或验证什么？"></textarea></label>
      ${files.length ? html`<select aria-label="附上任务文件" disabled=${busy} value=${attachment}
        onChange=${e => setPin(e.currentTarget.value)}>
        <option value="">附上任务文件（可选）</option>
        ${files.map(path => html`<option key=${path} value=${path}>${path}</option>`)}
      </select>` : null}` : null}
    ${error ? html`<div class="qc-err" role="alert">${error}</div>` : null}
    <div class="review-actions">
      ${!mode ? html`
        <button type="button" class="cmp-btn is-ghost" data-act="drop" onClick=${() => setMode('drop')}>放弃工作项</button>
        <button type="button" class="cmp-btn is-primary" data-act="retry" title="Retry" onClick=${() => setMode('retry')}>重置并重试</button>`
      : html`
        <button type="button" class="cmp-btn is-ghost" data-act="cancel" disabled=${busy} onClick=${() => { setError(''); setMode(''); }}>取消</button>
        <button type="button" class=${cx('cmp-btn', retry ? 'is-primary' : 'is-danger')} data-act="confirm"
          disabled=${busy || (retry && human && !note.trim())} onClick=${submit}>${busy ? '提交中…' : retry ? '确认重试' : '确认放弃'}</button>`}
    </div>
    </div>`}
  </section>`;
}

// Thread view: the root's Brief, then every card of its branch as a sibling, in board order
// (docs/design/work-item-ui-unification.md §4).
// - The root has produced nothing yet (planned / waiting / dropped): its status stays inline on the Brief card.
// - The only card is the root's own output: `.th-deliverable` right below the Brief, no divider.
// - Anything else: `.th-convo` opens with `── N messages ──` and lists the cards.
export function ItemView({ task, item, thread, composerReason, selected, ctx }) {
  const keys = itemsOf(task).map((i) => i.key);
  const branch = branchThread(task, item.key);
  const cards = branch.cards;
  const labels = branchRoles(task, item, branch.steps);
  // Preserve branchThread's retry, review and staged order. Insert each conversation
  // record at its own timestamp, independent of later turns on the same step.
  const members = new Set(branch.items.map(i => i.key));
  const topics = (ctx.topics || []).filter(({ topic }) => members.has(topic.anchorItem) && topic.target?.kind !== 'diff');
  const timeline = [];
  let next = 0;
  for (const card of cards) {
    const staged = card.kind === 'status' && card.item.state === 'staged';
    while (next < topics.length && (staged || topics[next].block.ts < card.ts)) timeline.push(topics[next++]);
    timeline.push(card);
  }
  timeline.push(...topics.slice(next));
  // The marked turns follow the prop; a click switches them here at once while the server is told.
  const mine = useRef({ src: null, set: new Set() });
  const [, redraw] = useState(0);
  if (mine.current.src !== ctx.bookmarks || !mine.current.src) mine.current = { src: ctx.bookmarks, set: new Set(ctx.bookmarks || []) };
  const marked = mine.current.set;
  const marks = ctx.bookmarks ? { has: t => marked.has(t), set: (t, on) => {
    if (on) marked.add(t); else marked.delete(t);
    if (ctx.bookmarked) ctx.bookmarked(t, on);
    redraw(n => n + 1);
    postBookmark(ctx, task.id, t, on);
  } } : null;
  leadTurns(topics, marks);
  const root = isThreadRoot(item, task);   // role-less or director-container: children nest under it; director containers keep their own output
  const openForm = item.role === 'human' && cardOpen(item);
  const discussKey = 'discuss:' + task.id + ':' + item.key;
  const discussed = thread.discussionBlocks.some((b) => b.kind !== 'child');
  const discussDraft = openForm && !discussed && !!expand.get(discussKey);
  const hideOpenCard = openForm && (!!thread.commentInFlight || discussDraft);
  const produced = cards.some((c) => c.itemKey === item.key && (c.kind === 'turn' || c.kind === 'record' || c.kind === 'question'));
  const only = cards.length === 1 && cards[0].itemKey === item.key ? cards[0] : null;
  const pt = thread.card.primaryTurn;
  const ownRuns = (task.runs || []).filter((r) => r.item === item.key && r.health);
  const single = !!only && timeline[0] === only && !hideOpenCard && (only.kind === 'question'
    || (only.kind === 'record' && only.e === (thread.card.output || {}).e)
    || (only.kind === 'turn' && pt && only.turn.n === pt.n
      && (!!(pt.report || pt.blocked || !pt.finish) || item.state === 'done' || item.state === 'blocked')));
  const deliverable = single ? html`<div class="th-deliverable">
      <${Priors} turns=${only.priors} itemKey=${item.key} task=${task} />
      <${ItemOutput} task=${task} item=${item} thread=${thread} ctx=${ctx} inStream=${true} attrs=${{ 'data-card': only.id, ...(selected === only.id ? { 'data-selected': 'true' } : null) }} />
    </div>` : null;
  const pick = (e) => {
    const el = e.target.closest('[data-card]');
    if (!ctx.selectCard || !el || e.defaultPrevented || e.target.closest(OWN_CLICK) || String(window.getSelection() || '')) return;
    const c = cards.find((x) => x.id === el.getAttribute('data-card'));
    if (c && PICKABLE[c.kind]) ctx.selectCard({ itemKey: c.itemKey, turn: c.turn ? c.turn.n : null, id: c.id });
  };
  return html`<div class="th-view" key=${task.id + '/' + item.key} onClick=${pick}>
    <${ItemFullCard} task=${task} item=${item} thread=${thread} branch=${branch} ctx=${ctx} includeOutput=${!produced && !hideOpenCard}
      onShowCard=${discussDraft ? () => expand.delete(discussKey) : null} />
    ${policyRequests(task).filter(r => r.item === item.key).map(r =>
      html`<${PolicyCard} key=${r.id} taskId=${task.id} request=${r} ctx=${ctx} />`)}
    ${deliverable}
    ${ownRuns.length > 1 ? html`<${CostStack} runs=${ownRuns} />` : null}
    <div class="th-convo">
      ${branch.messageCount > 0 ? html`<${ReplyCount} n=${branch.messageCount} />` : null}
      ${withHistory(timeline, c => c.topic && c,
        c => ['turn', 'question', 'record'].includes(c.kind) || (c.kind === 'event' && c.b.e.action === 'RETRY'),
        c => c.topic
        ? html`<${Topic} key=${'topic:' + c.block.key} model=${c} ctx=${ctx} about=${c.topic.anchorItem} marks=${marks} />`
        : single ? null : html`<${BranchCard} key=${c.kind + ':' + c.id} roleLabel=${labels.get(c.itemKey)} task=${task} card=${c} root=${item.key} keys=${keys} selected=${selected === c.id} ctx=${ctx} />`,
        rows => new Set(rows.flatMap(c => markedIds(c, marked))).size)}
      ${ctx.reviewAction && task.run !== 'closed' && branch.items.filter(i => i.state === 'blocked' && i.review_state)
        .map(i => html`<${ReviewDecision} key=${'review:' + i.key + ':' + i.review_state} item=${i} ctx=${ctx} />`)}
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

// " / Item title    ← 返回时间线  Esc" after the task title in the center bar: no "Tasks /", no t<n>
export function ItemCrumb({ title, onBack, state, cost }) {
  return html`<span class="th-crumb-sep">/</span><b class="th-crumb-item truncate" title=${title}>${crumbTitle(title)}</b>
    ${state ? html`<span class="branch-status">${{ running: '运行中', done: '已完成', blocked: '受阻', you: '需答复', planned: '待执行', dropped: '已放弃' }[state]} · $${(cost || 0).toFixed(3)}</span>` : null}
    <button type="button" class="th-back" onClick=${onBack} title="返回时间线 (Esc)">← 返回时间线 <span class="kbd">Esc</span></button>`;
}

