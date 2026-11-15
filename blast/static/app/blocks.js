// Thread blocks that are plain components: day separators, messages and one-line events.
// The page script builds each block's model (plain data); these only draw it and keep the
// reader's open/closed choices in the store.
import { useState, useLayoutEffect, useRef, useEffect } from 'preact/hooks';
import { html } from './html.js';
import { expand } from './store.js';
import { Icon } from './icons.js';
import { FileLinks } from './file-link.js';

const raw = (markup) => ({ __html: markup });
const cx = (...parts) => parts.filter(Boolean).join(' ');

// A day, or "Planned" above the work not started yet (cls: 'is-plan')
export function DaySep({ model }) {
  return html`<div class=${cx('day-sep', model.cls)}><span>${model.label}</span></div>`;
}

// The rail marker of a message: a person's face (initials, or a figure for "You"), else a small dot in
// the agent's role colour. speaker: lib/models.js speakerModel
export function SpeakerMark({ speaker: sp }) {
  if (sp.person) {
    return html`<span class="face" title=${sp.title} aria-hidden="true">${sp.initials || html`<${Icon} name="person" />`}</span>`;
  }
  return html`<span class="msg-dot" style=${'--hue: ' + sp.hue} aria-hidden="true"></span>`;
}

// Who, on the head line: a person's name (and who typed it for them), else the agent's role pill
export function SpeakerName({ speaker: sp }) {
  if (sp.person) {
    return html`<span class="msg-author" title=${sp.title}>${sp.name}</span>${sp.via ? html`<span class="msg-via">via ${sp.via}</span>` : null}`;
  }
  return html`<span class="msg-who" style=${'--hue: ' + sp.hue} title=${sp.title}>${sp.name}</span>`;
}

// The questions hanging under a message or an item, each a link into its thread (Slack's thread line):
// "? Decide the deck's role… · waits for you · 1 reply". items: lib/models.js subthreadModel
export function Subthreads({ items, ctx }) {
  if (!items || !items.length) return null;
  return html`<div class="subthreads">${items.map((q) => html`<button type="button" key=${q.key} class=${cx('subthread', 'is-' + q.st)}
      data-item=${q.key} title=${q.open ? 'Open the question to answer it' : 'Open the question'}
      onClick=${() => ctx.openItem(q.key, { focus: q.open })}>
    <i class="st-mark">${q.mark}</i><span class="st-title">${q.title}</span><span class="st-state">${q.label}</span>
    ${q.replies ? html`<span class="st-replies"><${Icon} name="reply" />${q.replies}</span>` : null}
  </button>${q.answer ? html`<div class="st-answer" key=${q.key + ':a'}><${SpeakerName} speaker=${q.answer.speaker} />
    <div class="st-answer-text" dangerouslySetInnerHTML=${raw(q.answer.html)}></div></div>` : null}`)}</div>`;
}

// model: { eid, cont, author, speaker (speakerModel), kind:{label,tick}, model, time, timeTitle,
//          leadHtml, facts:[{k,v}], files, counts, foldMeta, isNew }
export function Message({ model: m, ctx }) {
  const open = expand.get(m.eid) === true;
  const [clamped, setClamped] = useState(false);
  const root = useRef(null);
  const text = useRef(null);

  // A long message shows its first lines; measure after every render and on resize
  const measure = () => {
    if (open || !text.current) return;
    const c = text.current.scrollHeight > text.current.clientHeight + 2;
    setClamped((was) => (was === c ? was : c));
  };
  useLayoutEffect(measure);
  useEffect(() => {
    window.addEventListener('resize', measure);
    return () => window.removeEventListener('resize', measure);
  });

  const setOpen = (on) => {
    expand.set(m.eid, on);
    if (!on && root.current) {
      const scroller = document.getElementById('center-scroll');
      if (scroller && root.current.getBoundingClientRect().top < scroller.getBoundingClientRect().top) {
        // after Preact has drawn the closed state
        setTimeout(() => root.current && root.current.scrollIntoView({ block: 'start' }), 0);
      }
    }
  };
  const onText = (e) => {
    // Clicking a cut-off message opens it; links and text selection still work
    if (!clamped || open || e.target.closest('a') || String(window.getSelection() || '')) return;
    setOpen(true);
  };

  const hasMore = open || clamped;
  const cls = cx(m.isNew && 'is-new', 'msg', m.cont && 'is-cont', m.speaker.person && 'is-person', m.foldMeta && 'has-meta', open && 'is-open', hasMore && 'has-more');
  return html`<article class=${cls} id=${'entry-' + m.eid} data-eid=${m.eid} ref=${root}>
    <div class="msg-gutter">${m.cont ? null : html`<${SpeakerMark} speaker=${m.speaker} />`}</div>
    <div class="msg-main">
      <header class="msg-head">
        ${m.cont ? null : html`<${SpeakerName} speaker=${m.speaker} />`}
        <span class="msg-kind">${m.kind.label}</span>
        ${m.model ? html`<span class="msg-model" title="Model that wrote this">${m.model}</span>` : null}
        <span class="msg-time" title=${m.timeTitle}>${m.time}</span>
        ${m.eid ? html`<button type="button" class="msg-id" onClick=${() => ctx.copyText(m.eid)} title="Copy entry id">${m.eid}</button>` : null}
      </header>
      <div class=${cx('msg-text', !open && clamped && 'is-clamped')} ref=${text} onClick=${onText}
        dangerouslySetInnerHTML=${raw(m.leadHtml || '<div class="rich-empty">No summary.</div>')}></div>
      <button type="button" class="msg-more" onClick=${() => setOpen(!open)}>
        <span class="more">Show more</span><span class="less">Show less</span>
        ${m.counts ? html`<span class="cnt">${m.counts}</span>` : null}
        <${Icon} name="chev" />
      </button>
      ${m.facts.length || m.files.length ? html`<div class="msg-meta">
        ${m.facts.length ? html`<div class="msg-facts">${m.facts.map((f, i) => html`<span key=${i}>${f.k} <b>${f.v}</b></span>`)}</div>` : null}
        <${FileLinks} files=${m.files} cls="msg-files" ctx=${ctx} />
      </div>` : null}
      <${Subthreads} items=${m.questions} ctx=${ctx} />
    </div>
  </article>`;
}

// model: { eid, cls, title, icon, labelHtml, headHtml, bodyHtml, expandable, open, isNew }
export function EventRow({ model: m }) {
  const stored = m.eid ? expand.get(m.eid) : undefined;
  const open = m.expandable && (stored !== undefined ? stored : !!m.open);
  const toggle = (e) => {
    if (e && (e.target.closest('a') || String(window.getSelection() || ''))) return;
    if (m.eid) expand.set(m.eid, !open);
  };
  const key = (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    e.preventDefault();
    if (m.eid) expand.set(m.eid, !open);
  };
  const cls = cx(m.isNew && 'is-new', 'evt', m.cls, m.expandable && 'is-expandable', open && 'is-open');
  const label = html`<span class="evt-label" dangerouslySetInnerHTML=${raw(m.labelHtml)}></span>
    <span class="evt-head" dangerouslySetInnerHTML=${raw(m.headHtml)}></span>
    ${m.expandable ? html`<${Icon} name="chev" class="evt-chev" />` : null}`;
  // id and title are DOM properties: passing null would leave them as empty attributes
  const attrs = {};
  if (m.eid) { attrs.id = 'entry-' + m.eid; attrs['data-eid'] = m.eid; }
  if (m.title) attrs.title = m.title;
  return html`<div class=${cls} ...${attrs}>
    <span class="evt-icon"><${Icon} name=${m.icon} /></span>
    ${m.expandable
      ? html`<div class="evt-line" role="button" tabindex="0" aria-expanded=${String(open)} onClick=${toggle} onKeyDown=${key}>${label}</div>
          <div class="evt-body" dangerouslySetInnerHTML=${raw(m.bodyHtml)}></div>`
      : html`<div class="evt-line">${label}</div>`}
  </div>`;
}
