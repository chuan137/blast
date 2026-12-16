import { PolicyCard } from './policy-card.js';
import { policyRequests } from './lib/inbox.js';
// The thread view of one item (docs/design/work-item-ui-unification.md §4): the item as one card (ItemFullCard),
// then the cards of its branch — runs, replies, the agent's comments, questions. The page docks the composer under it.
//
// props: { task, item, thread (lib/thread.js itemThread of the item), composerReason, ctx }
// ctx: { openFile(key), openDiff(item), fileModel(f), copyText(text), replyTo(item), retryComment(item),
//   selectCard({ itemKey, turn, id }) }; selected: the id of the card the right panel is showing
import { Fragment } from 'preact';
import { useState } from 'preact/hooks';
import { html } from './html.js';
import { expand } from './store.js';
import { useTick } from './hooks.js';
import { Icon } from './icons.js';
import { FileLinks, RefChips } from './file-link.js';
import { promptParts, InputPrompt, InputForm, OutputForm } from './item-io.js';
import { Message, runTools } from './blocks.js';
import { statusChips } from './field-value.js';
import { CostStack, RunHealth, healthOf } from './run-health.js';
import {
  ROLE_HUE, ITEM_MARK, renderLead, renderRich, cleanLead, outputAttachments, fmtClock, fmtFull, plural,
  pendingLabel, OUTCOME_WORD, renderReplyText, turnHeadline, itemsOf, renderInline, branchThread, personDrop,
  headline, speakerModel, askerOf, workingLine, storyState, hasCard, cardOpen, generatedSummary, itemIO, itemHeadline, groupHeadline,
  messages as messageLabel, summaryText, summaryTitle, entriesOf, lastOf,
  composerModel, branchRoles, containerSpeaker, isThreadRoot, threadStoryState, threadTakeaway, runResumeCommand,
  fieldRows, reportFieldRows, isDirector,
} from './lib/index.js';

const raw = (markup) => ({ __html: markup });
const cx = (...parts) => parts.filter(Boolean).join(' ');
const lead = (s) => renderLead(cleanLead(String(s || '').trim()));
const STATE_TONE = { blocked: 'amber', you: 'amber', running: 'blue', done: 'green' };

// A step's diff: one click opens it in the Changes tab (the one diff view, app/changes.js)
function DiffLink({ git, item, ctx, turn }) {
  if (turn && git?.turn_diff_ref && git.turn_files !== 0) {
    return html`<button type="button" class="msg-diff" data-diff=${item} title="Open this turn’s diff"
      onClick=${() => ctx.openFile(git.turn_diff_ref)}>± turn ${turn} · ${plural(git.turn_files, 'file')}</button>`;
  }
  if (!git || !git.diff_ref || !(git.files || []).length || !item) return null;
  return html`<button type="button" class="msg-diff" data-diff=${item} title="Open this diff in the Changes tab"
    onClick=${() => ctx.openDiff(item)}>± ${plural(git.files.length, 'file')} · <span class="dv-a">+${git.added || 0}</span> <span class="dv-d">−${git.deleted || 0}</span></button>`;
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
  return html`<div class="msg-text is-full msg-blocked"><b>Blocked</b>${body ? html` · <span dangerouslySetInnerHTML=${raw(body)}></span>` : null}</div>`;
}

function turnTools(t, sid, replyKey, ctx) {
  return runTools({ replyKey, sessionCmd: runResumeCommand({ session_id: sid, cwd: t && t.cwd }) }, ctx);
}

// Keep each run's disclosure stable across live updates, including when a running turn finishes.
function TurnMessage({ t, model, ctx }) {
  if (!t) return html`<${Message} model=${model} ctx=${ctx} />`;
  const key = 'turn:' + t.id;
  const open = expand.get(key) !== false;
  const label = ['turn ' + t.n, t.failure?.outcome, t.kind === 'restart' ? 'restart' : t.kind === 'reply' ? 'reply turn' : ''].filter(Boolean).join(' · ');
  const disclosure = html`<button type="button" class="msg-chip th-turn-toggle" aria-expanded=${open} onClick=${() => expand.set(key, !open)}>
    <span aria-hidden="true">${open ? '▾' : '▸'}</span> ${label}</button>`;
  return html`<${Message} ctx=${ctx} model=${{ ...model, headExtra: html`${disclosure}${model.headExtra}`,
    ...(!open && { title: null, body: null, bodyHtml: '', attach: null }) }} />`;
}

// One settled (or failed) run as its own card; the failed attempts before it stay light, on top of it
function Turn({ card, roleLabel, health = null, open = false, label = null, of, attrs, ctx }) {
  const t = card.turn, item = card.item, itemKey = card.itemKey;
  const sp = { ...speakerModel({ author: t.role || t.author }), ...roleLabel };
  const rep = t.report;
  const out = rep ? outcomeOf(rep.summary) : null;
  const stop = t.blocked ? outcomeOf(t.blocked.summary) : null;
  const outputRows = reportFieldRows(item, rep);
  const git = card.latest ? (t.git || item.git) : t.git?.turn_diff_ref && t.git.turn_files !== 0 ? t.git : null;
  const { files, refs } = outputAttachments(rep ? [rep] : [], outputRows, git);
  const hasAttach = files.length || refs.length || (git && (git.files || []).length);
  const model = {
    speaker: sp, statKey: itemKey, label, time: fmtClock(t.ts), timeTitle: fmtFull(t.ts), cls: cx('is-turn', 'is-output', t.blocked ? 'is-blocked' : rep && 'is-done'),
    attrs: { ...attrs, 'data-turn': t.n, title: t.sid ? 'session ' + t.sid : null },
    chips: statusChips(outputRows),
    headExtra: of,
    title: mainLine(stop || out),
    bodyHtml: out ? out.bodyHtml : '',
    body: html`
      ${stop ? html`<${BlockedNote} html=${stop.bodyHtml} />` : null}
      <${OutputForm} rows=${outputRows} ctx=${ctx} />
      <${RunHealth} health=${health} />
      ${t.failure ? html`<${Failure} t=${t} />` : null}
      ${t.outcome === 'ran' && !t.failure ? html`<div class="msg-muted">The run ended without a report.</div>` : null}`,
    attach: hasAttach ? html`<div class="msg-attach"><${RefChips} refs=${refs} ctx=${ctx} /><${FileLinks} files=${files.map(ctx.fileModel)} cls="msg-files" ctx=${ctx} /><${DiffLink} git=${git} turn=${t.n} item=${itemKey} ctx=${ctx} /></div>` : null,
    stats: turnMeta(t) || null,
    tools: turnTools(t, t.sid, open ? itemKey : '', ctx),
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

function Record({ e, item, roleLabel, replyKey = '', label = null, of, attrs, ctx }) {
  const sp = { ...speakerModel(e), ...roleLabel };
  const out = outcomeOf(e.summary);
  const rows = e.form ? reportFieldRows(item, e) : [];
  const { files, refs } = outputAttachments([e], rows);
  const model = { speaker: sp, label, time: fmtClock(e.timestamp), timeTitle: fmtFull(e.timestamp),
    chips: [{ label: String(e.action || '').toLowerCase() }, ...statusChips(rows)], attrs, headExtra: of,
    tools: runTools({ replyKey }, ctx),
    cls: e.action === 'BLOCKED' ? 'is-blocked' : '', title: mainLine(out), bodyHtml: out.bodyHtml };
  if (rows.length) model.body = html`<${OutputForm} rows=${rows} ctx=${ctx} />`;
  if (files.length || refs.length) {
    model.attach = html`<div class="msg-attach"><${RefChips} refs=${refs} ctx=${ctx} /><${FileLinks} files=${files.map(ctx.fileModel)} cls="msg-files" ctx=${ctx} /></div>`;
  }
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
      <span class="msg-muted">turn ${t.n} · ${word} · ${fmtClock(t.ts)}</span>
      ${!t.failure && turnHeadline(t) ? html`<span class="th-fold-pv">— ${turnHeadline(t)}</span>` : null}
    </button>
    ${open ? html`<div class="th-prior-body">
      ${turnMeta(t) ? html`<div class="msg-muted">${turnMeta(t)}</div>` : null}
      ${e ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(lead(summaryText(e.summary)))}></div>` : null}
      <${RunHealth} health=${healthOf(task, t.id)} />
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
  const sid = pt ? pt.sid : '';
  const finishTs = open ? (item.added_at || 0) : pt && pt.finish && pt.finish.timestamp ? pt.finish.timestamp : (out && out.e && out.e.timestamp) || (rep && rep.timestamp) || 0;
  const model = pt && pt.model;
  const turns = item.turns || thread.turns.length;
  const cost = typeof item.cost_usd === 'number' && item.cost_usd > 0 ? '$' + item.cost_usd.toFixed(3) : pt && pt.cost !== null && pt.cost !== undefined ? '$' + pt.cost.toFixed(3) : '';
  const { files, refs } = outputAttachments([outputReport || item.output || {}], outputRows, git);
  const files_ = files.length || refs.length || (git && (git.files || []).length) ? html`<div class="msg-attach">
    <${RefChips} refs=${refs} ctx=${ctx} /><${FileLinks} files=${files.map(ctx.fileModel)} cls="msg-files" ctx=${ctx} /><${DiffLink} git=${git} item=${item.key} ctx=${ctx} /></div>` : null;
  const sp = human && open
    ? { person: false, name: (asker && asker.role) || item.added_by || 'agent', hue: askerHue, title: (asker && asker.role) || item.added_by || 'agent' }
    : human
    ? { person: true, name: out && out.author && !/^human$/i.test(out.author) ? out.author : 'You', title: (out && out.author) || 'human' }
    : { person: false, name: item.role || 'agent', hue: ROLE_HUE[item.role] || 'var(--text-faint)', title: model || item.role || 'agent' };
  // `question`: a yielded question's own title, the main line of its card in the stream
  const health = pt ? html`<${RunHealth} health=${healthOf(task, pt.id)} />` : null;
  const wrap = (stCls, headTags, inner, stats, chips, title) => {
    if (!inStream) {
      return html`<div class=${cx('msg-out', stCls)}>
        ${headTags ? html`<div class="msg-out-head">${headTags}</div>` : null}
        ${title ? html`<div class="msg-title" dangerouslySetInnerHTML=${raw(title.html)}></div>` : null}
        ${inner}
      </div>`;
    }
    const model = { speaker: sp.person ? { ...sp, name: sp.name } : sp, cls: cx('is-output', stCls),
      style: human ? '--out-hue: ' + askerHue : '',
      chips: chips || null,
      title: question ? { text: question } : title || null,
      time: finishTs ? fmtClock(finishTs) : '', timeTitle: finishTs ? fmtFull(finishTs) : '',
      stats: stats || null, statKey: item.key,
      attrs: { ...attrs, ...(pt ? { 'data-turn': pt.n } : null) },
      headExtra: of || headTags ? html`${of}${headTags}` : null, body: inner,
      tools: turnTools(pt, sid, task.run !== 'closed' ? item.key : '', ctx) };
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
        </div>${files_}`, stats);
    }
    if (human && outputRows.length) {
      return wrap('is-done', null, html`
        <${OutputForm} answers rows=${outputRows} noteText=${noteText} ctx=${ctx} />${files_}`, stats);
    }
    return wrap('is-done', null, html`
      ${question && oc && oc.title ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(lead(oc.title))}></div>` : null}
      ${oc && oc.bodyHtml ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(oc.bodyHtml)}></div>` : null}
      ${text ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(lead(text))}></div>` : !oc || !oc.title ? html`<div class="msg-muted">Done.</div>` : null}
      ${!human ? html`<${OutputForm} rows=${outputRows} ctx=${ctx} />` : null}${files_}${health}`, stats, !human ? statusChips(outputRows) : null, mainLine(oc));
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
      ${pt && pt.failure ? html`<${Failure} t=${pt} />` : null}${files_}${health}`, stats, null, mainLine(stop));
  }
  if (st === 'running') {
    const run = pt || null;
    return html`<${RunningOut} t=${run} item=${item} ctx=${ctx} inStream=${inStream} sp=${sp} attrs=${attrs} />`;
  }
  if (open && hasForm) {
    // in the stream an open question is a card of its own (like the changes card): no avatar, name or chips, just
    // the question and its options; once answered it becomes an ordinary message (the `done` branch below)
    if (inStream) {
      return html`<div class="qc-solo" ...${{ ...attrs, ...(pt ? { 'data-turn': pt.n } : null) }}>
        <${OutputForm} mode="editable" task=${task} item=${item} thread=${thread} ctx=${ctx} inThread=${!discussable} hideGoal=${!question} />
        ${question ? html`<${InputForm} io=${itemIO(item)} ctx=${ctx} />` : null}</div>`;
    }
    return wrap('is-open', null, html`<${OutputForm} mode="editable" task=${task} item=${item} thread=${thread} ctx=${ctx} inThread=${!discussable} hideGoal=${true} />`, null, [{ label: 'asks you', cls: 'is-ask' }]);
  }
  if (open || item.waits_for) {
    return wrap('is-waiting', null, html`<div class="msg-muted">Waiting for your answer…</div>`);
  }
  if (item.state === 'dropped') {
    const drop = human ? personDrop(task, item.key) : null;
    const why = drop ? String(summaryText(drop.summary) || '').trim() : '';
    return wrap('is-dropped', null, drop ? html`<span class="msg-qa-chip is-declined" data-dropped="1"><i class="msg-qa-no" aria-hidden="true">✕</i><b class="msg-qa-v">Dropped</b>${why ? html`<span class="msg-qa-k">: ${why}</span>` : null}</span>`
      : html`<div class="msg-muted">Dropped</div>`);
  }
  return wrap('is-waiting', null, html`<div class="msg-muted">${item.queued ? 'Queued for the next turn…' : item.state === 'staged' ? 'Staged · waiting for upstream step…' : st === 'waiting' || (item.after || []).length && st === 'planned' ? 'Waiting for dependencies…' : 'Waiting to start…'}</div>`);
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

// Under a root's card: the takeaway's points and the thread's rolled-up diff — never a synthetic output of its
// own; its steps are its thread.
function ThreadOutcome({ item, take, st, ctx }) {
  const g = item.thread_git;
  const diff = g && (g.files || []).length ? html`<button type="button" class="msg-diff" title="Open this diff in the Changes tab"
    onClick=${() => ctx.openDiff(item.review_steps ? item.key : '')}>± ${plural(g.files.length, 'file')} · <span class="dv-a">+${g.added || 0}</span> <span class="dv-d">−${g.deleted || 0}</span></button>` : null;
  const body = take ? take.bodyHtml : '';
  if (!body && !diff) return null;
  return html`<div class=${cx('msg-out', 'is-thread', st === 'done' ? 'is-done' : '')}>
    ${body ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(body)}></div>` : null}
    ${diff ? html`<div class="msg-attach">${diff}</div>` : null}
  </div>`;
}

function Handoff({ task, item, ctx, message = false }) {
  const [preview, setPreview] = useState(null);
  const transfer = item.transfer;
  if (!transfer || !item.role || item.role === 'human' || item.state === 'dropped') return null;
  const { owner, recipient, ruling, open, pins, target } = transfer;
  if (target && target !== item.key) return null;
  const canPreview = !!ctx.previewItem && task.run !== 'closed' && !!recipient;
  const settled = Object.entries(transfer.dispositions || {}).filter(([, state]) => state !== 'still_open');
  if (!canPreview && !ruling && !open?.length && !settled.length) return null;
  const load = async (cwd) => {
    setPreview({ busy: true });
    try { setPreview(await ctx.previewItem(task.id, recipient, cwd)); }
    catch (error) { setPreview({ error: error.message }); }
  };
  return html`<section class=${cx('th-handoff', message && 'is-message')} aria-label=${'Handoff for ' + item.key}>
    <div class="th-handoff-head">${message ? null : html`<strong>${item.key}</strong>`}
      ${!message && owner ? html`<span>With ${owner}</span>` : null}
      ${canPreview ? html`<button type="button" class="msg-sys-btn" title=${'Preview the context for a fresh session on ' + recipient}
        aria-expanded=${preview !== null} disabled=${preview?.busy} onClick=${() => preview ? setPreview(null) : load()}>${preview === null ? 'Preview context' : 'Hide preview'}</button>` : null}
    </div>
    ${ruling ? html`<div class="th-ruling"><b>Decision · ${ruling.id}</b> ${ruling.prompt || summaryText(ruling.summary)}</div>` : null}
    ${(open || []).map(issue => html`<div key=${issue.id}>Open · ${issue.id} · ${summaryTitle(issue.summary)}</div>`)}
    ${settled.length ? html`<div class="msg-muted">${settled.map(([id, state]) => id + ' ' + state).join(' · ')}</div>` : null}
    ${pins?.length ? html`<div>Next attempt · ${pins.join(' · ')}</div>` : null}
    ${preview?.cwd ? html`<div class="msg-muted">Preview directory · ${preview.directories.length > 1
      ? html`<select aria-label="Preview directory" value=${preview.cwd} onChange=${e => load(e.target.value)}>
          ${preview.directories.map(dir => html`<option value=${dir}>${dir}</option>`)}
        </select>` : preview.cwd}</div>` : null}
    ${preview ? html`<pre role="status">${preview.busy ? 'Loading…' : preview.error || preview.preview}</pre>` : null}
  </section>`;
}

function ItemFullCard({ task, item, thread, ctx, branch, includeOutput = true, onShowCard = null }) {
  const human = item.role === 'human';
  const root = isThreadRoot(item);   // role-less: headed as a container and reads as its thread
  const st = item.state === 'done' ? 'done' : root ? threadStoryState(task, item) : storyState(item);
  const tone = STATE_TONE[st] || '';
  const inp = itemIO(item);
  const message = item.why?.kind === 'message';
  const questions = !item.parent && isDirector(item.role, task)
    ? itemsOf(task).filter(it => it.parent === item.key && it.role === 'human') : [];
  const card = thread.card || {};
  const asker = human ? askerOf(task, item) : null;
  const by = root ? '' : item.role;
  const hue = human ? ((asker && asker.role && ROLE_HUE[asker.role]) || 'var(--accent-amber)') : (ROLE_HUE[by] || 'var(--text-faint)');
  const after = item.after || [];
  const decl = [];
  if (after.length) decl.push(html`<span key="after">after ${after.map((k, i) => html`<${Fragment} key=${k}>${i ? ', ' : ''}<a class="th-after" href=${'#' + encodeURIComponent(task.id) + '/' + encodeURIComponent(k)}>${k}</a><//>`)}</span>`);
  if (item.template) decl.push(html`<span key="template">template ${item.template}</span>`);
  const speaker = root ? containerSpeaker(task, item, st) : { person: false, name: human ? (asker.role || item.added_by || 'agent') : by || 'agent', hue, title: by || 'agent' };
  const badge = st === 'done' || st === 'running' || (human && st === 'you') ? null : { label: ITEM_MARK[st] || '○', cls: 'is-' + st, title: st };
  const chips = [];
  if (human) chips.push({ label: item.state === 'done' ? 'asked' : 'asks you', cls: 'is-ask' });
  if (item.group) chips.push({ label: item.group, tip: 'Feature group' });
  if (!root && !human && includeOutput && st === 'done') chips.push(...statusChips(fieldRows(item)));
  const group = branch.steps.length > 0;
  const take = root && !group ? takeawayOf(task, item, st) : null;
  const prompt = promptParts(inp, !group && !take);
  if (group) chips.push({ label: branch.steps.filter(s => s.state === 'done').length + '/' + branch.steps.length + ' done' });
  const model = {
    speaker, statKey: item.key, labelInHead: root, label: take ? { text: inp.headline, tip: inp.headline } : null, cls: cx('is-root', 'st-' + st), attrs: { 'data-card-item': item.key }, time: item.added_at ? fmtClock(item.added_at) : '',
    timeTitle: item.added_at ? fmtFull(item.added_at) : '', badge, chips,
    tools: runTools({ askKey: item.key, replyKey: task.run !== 'closed' && composerModel(task, item, null).visible ? item.key : '' }, ctx),
    headExtra: decl.length ? html`<span class="msg-decl">${decl.map((d, i) => html`<${Fragment} key=${i}>${i ? ' · ' : ''}${d}<//>`)}</span>` : null,
    title: group ? { text: groupHeadline(item, branch.steps) } : take ? { html: take.titleHtml } : { text: prompt.title },
    body: html`<${InputPrompt} body=${prompt.body} foldKey=${'brief:' + task.id + ':' + item.key} done=${st === 'done'} />
      <${InputForm} io=${inp} message=${message} ctx=${ctx} />
      ${branch.items.filter(step => !group || !branch.cards.some(c => c.itemKey === step.key)).map(step => html`<${Handoff} key=${step.key + ':' + (task.total_entries || 0)} task=${task} item=${step} message=${message && step.key === item.key} ctx=${ctx} />`)}
      ${questions.map(q => html`<div key=${q.key} class="msg-muted">
        <a class="th-after" href=${'#' + encodeURIComponent(task.id) + '/' + encodeURIComponent(q.key)}>${itemHeadline(q)}</a> · ${q.output?.title || q.result || (q.waits_for === 'answer' ? 'Waiting for your answer' : q.state)}
      </div>`)}
      ${root ? html`<${ThreadOutcome} item=${item} take=${take} st=${st} ctx=${ctx} />` : null}
      ${!root && includeOutput ? html`<${ItemOutput} task=${task} item=${item} thread=${thread} ctx=${ctx} inStream=${false} />` : null}
      ${onShowCard ? html`<div class="msg-out is-discussing"><span class="msg-muted">Discussing in thread…</span> <button type="button" class="msg-sys-btn" data-act="show-card" onClick=${onShowCard}>Show question card</button></div>` : null}`,
  };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

function RunningOut({ t, item, open = false, ctx, inStream, sp, of = null, attrs = null }) {
  useTick(1000);
  const w = t && t.ts ? workingLine(t.ts, Date.now() / 1000) : { text: 'working…' };
  const note = t && t.notes && t.notes.length ? t.notes[t.notes.length - 1] : null;
  const inner = html`
    <div class="msg-wait"><${Icon} name="dots" /> <span class="msg-muted">${w.text}</span></div>
    ${note ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(renderInline(summaryTitle(note.summary)))}></div>` : null}`;
  if (!inStream) return html`<div class="msg-out is-running">${inner}</div>`;
  const stats = t && t.model;
  const model = { speaker: sp, cls: 'is-output is-running', title: { text: itemHeadline(item) }, time: t && t.ts ? fmtClock(t.ts) : '', stats, body: inner,
    attrs: { ...attrs, ...(t ? { 'data-turn': t.n } : null) }, headExtra: of,
    tools: turnTools(t, t && t.sid, open ? item.key : '', ctx) };
  return html`<${TurnMessage} t=${t} model=${model} ctx=${ctx} />`;
}

// One card of the branch (lib/thread.js branchThread). A card of a step below the root names that step.
function BranchCard({ task, card, roleLabel, root, keys, selected, ctx, step }) {
  const { item, itemKey } = card;
  const child = itemKey !== root;
  const open = task.run !== 'closed';
  const label = itemHeadline(item);
  const canReply = open && composerModel(task, item, null).visible;
  const replyKey = canReply && item.role !== null ? itemKey : '';
  const stepName = step ? html`<strong class="msg-context">${itemKey}</strong>` : null;
  const ctxLabel = child ? { text: label, tip: label } : null;
  // `of`: inline step label for compact / divider rows; full cards take `label` and use @ in .msg-tools
  const of = child ? html`<span class="msg-context" title=${label}>${label}</span>` : null;
  const attrs = { 'data-card': card.id, ...(child ? { 'data-child': itemKey } : null), ...(selected ? { 'data-selected': 'true' } : null) };
  if (card.kind === 'routing') {
    return html`<div class="th-route" data-card=${card.id}>
      <button type="button" class="msg-sys-btn" onClick=${() => ctx.openItem(itemKey)}>${itemKey} ↗</button>
      ${summaryTitle(card.e.summary)}</div>`;
  }
  if (card.kind === 'turn') {
    const t = card.turn;
    const priors = html`<${Priors} turns=${card.priors} itemKey=${itemKey} task=${task} />`;
    if (t.report || t.blocked || t.finish) return html`${priors}<${Turn} card=${card} roleLabel=${roleLabel} health=${healthOf(task, t.id)} open=${!!replyKey} label=${ctxLabel} of=${stepName} attrs=${attrs} ctx=${ctx} />`;
    const role = item.role || t.role || 'agent';
    const sp = { person: false, name: role, hue: ROLE_HUE[role] || 'var(--text-faint)', title: t.model || role, ...roleLabel };
    return html`${priors}<${RunningOut} t=${t} item=${item} open=${!!replyKey} ctx=${ctx} inStream=${true} sp=${sp} of=${stepName} attrs=${attrs} />`;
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
  if (card.kind === 'record') return html`<${Record} e=${card.e} roleLabel=${roleLabel} item=${item} replyKey=${replyKey} label=${ctxLabel} of=${stepName} attrs=${attrs} ctx=${ctx} />`;
  if (card.kind === 'exhausted') {
    return html`<div class="msg-divider is-warn" ...${attrs} title=${summaryText(card.e.summary)}>${of}restarts ran out · ${summaryTitle(card.e.summary) || 'the item is blocked'}${isDirector(item.role, task) ? ' · Retry or drop it' : ' · the item waits for your reply'}</div>`;
  }
  if (card.kind === 'event') {
    const b = card.b;
    return html`<div class="msg-divider" ...${attrs}>${of}<span>${b.label}${b.text ? ' · ' + b.text.split('\n')[0] : ''}</span></div>`;
  }
  // not started: the same two lines (who and how it stands, then the step's title); no message, never picked
  const role = item.role || 'step';
  const model = { speaker: { person: false, name: role, hue: ROLE_HUE[role] || 'var(--text-faint)', title: role, ...roleLabel },
    headExtra: stepName, cls: cx('is-status', item.state === 'dropped' ? 'st-dropped' : 'st-planned', item.state === 'staged' && 'is-staged'),
    attrs: { ...attrs, 'data-status': item.state }, chips: [{ label: item.state, cls: 'is-tag' }],
    tools: runTools({ replyKey }, ctx),
    title: { text: label } };
  return html`<${Message} model=${model} ctx=${ctx} />`;
}

// The cards that stand for a round or an answer: picking one shows its Input / Output in the right panel
const PICKABLE = { turn: 1, reply: 1, comment: 1, question: 1, record: 1 };
// a click on one of these does its own job and picks nothing
const OWN_CLICK = 'a, button, input, textarea, select, label, summary, [role="button"], .qc, .th-prior, .msg-text.is-clamped';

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
  const steps = new Set(branch.steps.map(step => step.key));
  const lastCard = new Map(cards.map(c => [c.itemKey, c]));
  const root = isThreadRoot(item);   // a thread root never has an output of its own: its steps are its thread
  const openForm = item.role === 'human' && cardOpen(item);
  const discussKey = 'discuss:' + task.id + ':' + item.key;
  const discussed = thread.discussionBlocks.some((b) => b.kind !== 'child');
  const discussDraft = openForm && !discussed && !!expand.get(discussKey);
  const hideOpenCard = openForm && (!!thread.commentInFlight || discussDraft);
  const produced = cards.some((c) => c.itemKey === item.key && (c.kind === 'turn' || c.kind === 'record' || c.kind === 'question'));
  const only = cards.length === 1 && cards[0].itemKey === item.key ? cards[0] : null;
  const pt = thread.card.primaryTurn;
  const ownRuns = (task.runs || []).filter((r) => r.item === item.key && r.health);
  const single = !!only && !hideOpenCard && (only.kind === 'question'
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
      ${single ? null : cards.map((c) => html`<${Fragment} key=${c.kind + ':' + c.id}>
        <${BranchCard} roleLabel=${labels.get(c.itemKey)} step=${steps.has(c.itemKey)} task=${task} card=${c} root=${item.key} keys=${keys} selected=${selected === c.id} ctx=${ctx} />
        ${steps.size && lastCard.get(c.itemKey) === c ? html`<${Handoff} key=${c.itemKey + ':' + (task.total_entries || 0)} task=${task} item=${c.item} ctx=${ctx} />` : null}
      <//>`)}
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

