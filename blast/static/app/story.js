// The plan thread's blocks: one per work item (earlier attempts live in its thread), plus the card for
// a run that belongs to no item. The page script builds each model; these draw it, keep the
// open/closed choices and the reply being typed in the store, and call back for anything
// that reaches the server.
import { html } from './html.js';
import { expand } from './store.js';
import { Icon } from './icons.js';
import { SpeakerName } from './blocks.js';
import { FileLink, FileLinks } from './file-link.js';
import { Block } from './html-bridge.js';
import { HumanCard } from './question-card.js';

const raw = (markup) => ({ __html: markup });
const cx = (...parts) => parts.filter(Boolean).join(' ');
const anchors = (ids) => ids.map((id, i) => html`<a key=${i} class="ac-anchor" id=${'entry-' + id}></a>`);

// "Target" / "Success criteria" folded under the item's headline
function Spec({ spec }) {
  const open = expand.get(spec.key) === true;
  return html`<details class="sb-spec" open=${open} onToggle=${(e) => expand.set(spec.key, e.currentTarget.open)}>
    <summary><span class="sb-spec-preview">${spec.preview}</span></summary>
    <div class="sb-spec-body">
      ${spec.targetHtml ? html`<div><div class="sb-spec-label">Target</div><${Block} html=${spec.targetHtml} /></div>` : null}
      ${spec.successHtml ? html`<div><div class="sb-spec-label">Success criteria</div><${Block} html=${spec.successHtml} /></div>` : null}
    </div></details>`;
}

// What a blocked item offers on its amber card. Replying and dropping take words, so they open the item's
// thread with the composer focused; Retry takes none and acts here. An item that waits for a person has no
// buttons here: its thread link is the way in (lib/models.js renderStoryBlock).
function Actions({ actions: a, ctx }) {
  const has = (act) => a.buttons.some((b) => b.act === act);
  const open = () => ctx.openItem(a.key, { focus: true });
  const act = (name) => ctx.submitItemAction(a.taskId, a.key, name);
  return html`<div class="sb-actions" data-act-for=${a.key}>
    ${has('approve') ? html`<button type="button" class="sb-btn is-primary" data-act="approve" onClick=${() => act('approve')}>Approve</button>` : null}
    ${has('reply') ? html`<button type="button" class=${cx('sb-btn', !has('approve') && 'is-primary')} data-act="reply" onClick=${open}>
      <${Icon} name="reply" />${a.human && a.waitsFor === 'answer' ? 'Answer' : 'Reply'}</button>` : null}
    ${has('resolve') ? html`<button type="button" class="sb-btn" data-act="resolve" title=${a.buttons.find((b) => b.act === 'resolve').title}
      onClick=${a.human ? () => act('resolve') : open}>${a.buttons.find((b) => b.act === 'resolve').label}</button>` : null}
    ${has('reject') ? html`<button type="button" class="sb-btn" data-act="reject" onClick=${open}>Reject…</button>` : null}
    ${a.session ? html`<button type="button" class="sb-btn is-ghost" data-act="session" title=${'Copy: ' + a.session} onClick=${() => ctx.copyText(a.session)}>Copy session</button>` : null}
    ${has('retry') ? html`<button type="button" class="sb-btn" data-act="retry" onClick=${() => act('retry')}>Retry</button>` : null}
    ${has('drop') ? html`<button type="button" class="sb-btn is-ghost" data-act="drop" onClick=${open}>Drop…</button>` : null}
  </div>`;
}

// Under an item whose thread has a conversation: "3 replies · you, implementer".
// thread: lib/models.js threadLink
function ThreadLine({ thread: t, ctx }) {
  return html`<div class="sb-thread">
    ${t.label || t.reply ? html`<button type="button" class="sb-thread-link" title=${t.label ? "Open this item's thread" : 'Open the thread and reply'}
      onClick=${() => ctx.openItem(t.key, t.reply ? { focus: !t.label } : undefined)}>
      <${Icon} name="reply" />${t.label || 'Reply'}</button>` : null}
    ${t.label && (t.people || []).length ? html`<span class="sb-thread-ppl">${t.people.map((p) => html`<b key=${p.name} class=${p.person ? 'is-person' : null}
      style=${'--hue: ' + p.hue}>${p.name}</b>`)}</span>` : null}
    ${t.note ? html`<span class="sb-thread-note">${t.note}</span>` : null}
  </div>`;
}

// The hover bar of an item: reply in its thread. (The session's resume command is the quiet copy icon on its first line.)
function HoverActions({ m, ctx }) {
  if (!m.acts || !m.acts.reply) return null;
  return html`<div class="sb-hover" role="toolbar" aria-label="Item actions">
    ${m.acts.reply ? html`<button type="button" onClick=${() => ctx.openItem(m.thread ? m.thread.key : m.key, { focus: true })}
      title="Open the thread and reply"><${Icon} name="reply" />Reply in thread</button>` : null}
  </div>`;
}

// A changed file in the Result: muted dir/ and the bold name, an anchor into the task diff
function DiffFileLink({ f, ctx }) {
  const i = f.path.lastIndexOf('/');
  return html`<button type="button" class="sr-file" data-path=${f.path} title=${f.path + ' · open in the task diff'}
    onClick=${() => ctx.openDiff('', f.path)}>
    <span class=${'dv-badge is-' + f.status}>${(f.status || 'modified')[0].toUpperCase()}</span>
    <span class="sr-path">${i >= 0 ? html`<span class="sr-dir">${f.path.slice(0, i + 1)}</span>` : null}<b>${f.path.slice(i + 1)}</b></span>
    <span class="sr-num"><span class="dv-a">+${f.added}</span> <span class="dv-d">−${f.deleted}</span></span></button>`;
}

// The Result card under its summary (lib/models.js resultParts): Changes row, Deliverables, chips, handoff last
function ResultParts({ res: r, ctx }) {
  const c = r.changes;
  const meta = c ? [c.files, c.branch, c.state].filter(Boolean) : [];
  return html`
    ${c ? html`<div class="sr-changes">
      <span class="sr-label">Changes</span>
      <span class="sr-stat"><span class="sr-seg"><span class="dv-a">+${c.added}</span> <span class="dv-d">−${c.deleted}</span></span>${meta.map((x) => html`<span key=${x} class="sr-seg"><span class="sr-sep"> · </span>${x}</span>`)}</span>
      <button type="button" class="sb-btn is-primary sr-review" onClick=${() => ctx.openDiff('')}>Review all changes</button>
    </div>` : null}
    ${r.deliverables.length ? html`<div class="sr-deliv">
      <span class="sr-label">Deliverables</span>
      <div class="sr-list">${r.deliverables.map((d, i) => d.kind === 'diff' ? html`<${DiffFileLink} key=${'d' + d.path} f=${d} ctx=${ctx} />`
        : d.kind === 'field' ? html`<div key=${'f' + i} class="sr-field" title=${d.src}><span class="sr-flabel">${d.label}</span>
          <span class="sr-fval" dangerouslySetInnerHTML=${raw(d.html)}></span></div>`
        : html`<${FileLink} key=${'a' + d.file.path} f=${d.file} ctx=${ctx} />`)}
        ${r.more ? html`<button type="button" class="sr-more" onClick=${() => ctx.openDiff('')}>+${r.more} more</button>` : null}</div>
    </div>` : null}
    ${r.chips.length ? html`<div class="sr-chips">${r.chips.map((x) => html`<span key=${x.kind} class=${cx('sr-chip', 'is-' + x.kind, x.cls)} title=${x.tip || null}>
      ${x.label}${x.sha ? html` <code>${x.sha}</code>` : null}</span>`)}</div>` : null}
    ${r.handoff.length ? html`<div class="sr-handoff"><span class="sr-label">Handoff</span><${FileLinks} files=${r.handoff} cls="sr-hfiles" ctx=${ctx} /></div>` : null}`;
}

// A done item's filled form fields (lib/models.js storyFormParts): short values as chips, long text in one fold
function FormParts({ form: f }) {
  const open = expand.get(f.key) === true;
  return html`<div class="sb-form">
    ${f.chips.length ? html`<div class="sb-form-chips">${f.chips.map((c) => html`<span key=${c.k} class=${cx('sb-chip', c.tone && 'is-' + c.tone)} data-field=${c.k}>${c.k}: <b>${c.v}</b></span>`)}</div>` : null}
    ${f.folds.length ? html`<details class="sb-form-fold" open=${open} onToggle=${(e) => expand.set(f.key, e.currentTarget.open)}>
      <summary><span class="sb-form-names">${f.folds.map((x) => x.k).join(' · ')}</span>${!open && f.folds[0].preview ? html`<span class="sb-form-pv"> — ${f.folds[0].preview}</span>` : null}</summary>
      <div class="sb-form-body">${f.folds.map((x) => html`<div key=${x.k} class="sb-form-sec" data-field=${x.k}>${f.folds.length > 1 ? html`<div class="sb-form-k">${x.k}</div>` : null}
        <div class="th-text" dangerouslySetInnerHTML=${raw(x.html)}></div></div>`)}</div>
    </details>` : null}
  </div>`;
}

export function StoryBlock({ model: m, ctx }) {
  const cls = cx(m.isNew && 'is-new', 'sb', 'sb-' + m.st, m.ready && 'sb-ready', m.result && 'sb-result', m.logic && 'sb-logic',
    m.acts && 'has-hover');
  return html`<article class=${cls} style=${'--sb-hue: ' + m.hue} data-eid=${m.eid} title=${m.tip}>
    ${anchors(m.anchors)}
    <${HoverActions} m=${m} ctx=${ctx} />
    <header class="sb-head">
      <i class="sb-mark" title=${m.stateTip}>${m.mark || null}</i>
      ${m.ask ? html`<span class="sb-who sb-asker" style=${'--sb-hue: ' + m.ask.hue}>${m.ask.name ? m.ask.name + ' ' : ''}${m.ask.verb}</span>` : null}
      ${m.role ? html`<span class="sb-who" style=${'--sb-hue: ' + m.hue} title=${m.model || null}>${m.role}</span>` : null}
      <b class="sb-title is-link" role="link" onClick=${() => ctx.openItem(m.key)} title="Open this item's thread">${m.title}</b>
      ${m.tag ? html`<span class="sb-tag">${m.tag}</span>` : null}
      ${m.bad ? html`<span class="ac-bad">${m.bad}</span>` : null}
      ${m.meta ? html`<span class="sb-meta" title=${m.metaTip || null}>${m.meta}</span>` : null}
      <span class="sb-end">
        <${FileLinks} files=${m.files} cls="sb-files" ctx=${ctx} />
        ${m.acts && m.acts.session ? html`<button type="button" class="sb-copy" onClick=${() => ctx.copyText(m.acts.session)}
          title=${'Copy session: ' + m.acts.session} aria-label="Copy session"><${Icon} name="copy" /></button>` : null}
      </span>
    </header>
    ${m.card ? html`<div class="sb-out sb-card"><${HumanCard} task=${m.card.task} item=${m.card.item} thread=${m.card.thread} ctx=${ctx} inThread=${false} hideGoal=${true} /></div>` : null}
    ${m.bodyHtml ? html`<div class="sb-out" dangerouslySetInnerHTML=${raw(m.bodyHtml)}></div>` : null}
    ${m.answer ? html`<div class="sb-answer"><${SpeakerName} speaker=${m.answer.speaker} /><div class="sb-out" dangerouslySetInnerHTML=${raw(m.answer.bodyHtml)}></div></div>` : null}
    ${m.form ? html`<${FormParts} form=${m.form} />` : null}
    ${m.res ? html`<${ResultParts} res=${m.res} ctx=${ctx} />` : null}
    ${m.spec ? html`<${Spec} spec=${m.spec} />` : null}
    ${m.diff ? html`<button type="button" class="sb-diff" data-diff=${m.diff.item} title="Open this diff in the Changes tab"
      onClick=${() => ctx.openDiff(m.diff.item)}>± ${m.diff.files} · <span class="dv-a">+${m.diff.added}</span> <span class="dv-d">−${m.diff.deleted}</span></button>` : null}
    ${m.actions ? html`<${Actions} actions=${m.actions} ctx=${ctx} />` : null}
    ${m.thread ? html`<${ThreadLine} thread=${m.thread} ctx=${ctx} />` : null}
  </article>`;
}

// A run that belongs to no item
export function AgentCard({ model: m, ctx }) {
  return html`<article class=${cx(m.isNew && 'is-new', 'ac', m.working && 'is-working')} style=${'--ac-hue: ' + m.hue} data-eid=${m.eid} title=${m.tip}>
    ${anchors(m.anchors)}
    <header class="ac-head"><b class="ac-role">${m.role}</b>
      ${m.model ? html`<span class="ac-model">${m.model}</span>` : null}
      ${m.working ? html`<${Icon} name="dots" /><span class="ac-model">working</span>` : null}
      ${m.bad ? html`<span class="ac-bad">${m.bad}</span>` : null}
      <span class="ac-meta">${m.meta}</span></header>
    ${m.outHtml ? html`<div class="ac-out msg-text" dangerouslySetInnerHTML=${raw(m.outHtml)}></div>` : null}
    <${FileLinks} files=${m.files} cls="ac-files" ctx=${ctx} />
  </article>`;
}
