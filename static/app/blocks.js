// Thread blocks that are plain components: day separators, messages and one-line events.
// The page script builds each block's model (plain data); these only draw it and keep the
// reader's open/closed choices in the store.
import { renderInline } from './lib/text.js';
import { useState, useLayoutEffect, useRef, useEffect } from 'preact/hooks';
import { html } from './html.js';
import { useTick } from './hooks.js';
import { fmtSpan } from './lib/thread.js';
import { expand } from './store.js';
import { Icon } from './icons.js';
import { FileLinks } from './file-link.js';

const raw = (markup) => ({ __html: markup });
const cx = (...parts) => parts.filter(Boolean).join(' ');
const escapeText = (t) => String(t == null ? '' : t).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

// Shared hover-toolbar actions: quote (“) as context on main timeline, @ reply-to in threads, >_ prompt, copy session.
export function runTools({ quoteKey, replyKey, promptRef, promptTitle, sessionCmd, extra }, ctx) {
  const tools = [];
  if (quoteKey && ctx && ctx.mentionItem) {
    tools.push({ icon: 'quote', title: 'Quote @' + quoteKey + ' as context', act: 'quote', onClick: () => ctx.mentionItem(quoteKey) });
  }
  if (replyKey && ctx && ctx.replyTo) {
    tools.push({ icon: 'at', title: 'Reply to @' + replyKey, act: 'reply-to', onClick: () => ctx.replyTo(replyKey) });
  }
  if (promptRef) tools.push({ icon: 'prompt', title: promptTitle || ('Open prompt: ' + promptRef), act: 'prompt', onClick: () => ctx.openFile(promptRef) });
  if (sessionCmd) tools.push({ icon: 'copy', title: 'Copy session: ' + sessionCmd, act: 'session', onClick: () => ctx.copyText(sessionCmd) });
  if (extra && extra.length) tools.push(...extra);
  return tools.length ? tools : null;
}

// Translate UI labels only. User text and field values pass through unchanged.
const labels = new Map(Object.entries({
  blocked: '受阻', running: '运行中', ready: '就绪', waiting: '等待中', staged: '待启动', queued: '排队中',
  dropped: '已放弃', planned: '待执行', done: '已完成', failed: '失败', 'asks you': '待答复', 'needs your answer': '待答复',
  'closed · resolved': '已解决', 'closed · abandoned': '已放弃', 'closed · budget limited': '预算耗尽',
  report: '报告', progress: '进度', reply: '回复', '✕ blocked': '受阻', item: '工作项', note: '记录',
  checkpoint: '检查点', drop: '放弃', retry: '重试', yield: '交接', delegate: '委派', reject: '拒绝',
  Resolved: '已解决', Abandoned: '已放弃', 'Budget limited': '预算耗尽', Planned: '待执行',
}));
export function stateText(label) { return labels.get(label) || label; }

export function RunProgress({ started, finished, summary, title }) {
  useTick(1000);
  const points = Array.isArray(summary?.points) ? summary.points : [];
  const note = points.find(p => typeof p === 'string' && p.startsWith('Agent 说明：'));
  const rawTitle = String(summary?.title || (typeof summary === 'string' ? summary : '')).replace(/^运行中检查点.*?·\s*/, '');
  const [sentence, tool] = rawTitle.split(/(?:^|\s*·\s*)(?=(?:Bash|Grep|Glob|Read|Write|Edit) )/, 2);
  const command = points.find(p => typeof p === 'string' && p.startsWith('当前步骤（最近记录）：'));
  const detail = command?.slice('当前步骤（最近记录）：'.length) || tool || (/^Bash /.test(rawTitle) ? rawTitle : '');
  const line = note?.slice('Agent 说明：'.length) || (sentence !== detail && !/^Bash /.test(sentence) && sentence) || title || '正在执行';
  const elapsed = started ? fmtSpan(Math.max(1, (finished || Date.now() / 1000) - started)) : '';
  return html`<div class="run-progress">
    <div><span dangerouslySetInnerHTML=${{ __html: renderInline(line.split('\n')[0]) }}></span><time>${elapsed}</time></div>
    ${detail ? html`<details><summary>查看命令</summary><pre>${detail}</pre></details>` : null}
  </div>`;
}

export function DaySep({ model }) {
  return html`<div class=${cx('day-sep', model.cls)}><span>${stateText(model.label)}</span></div>`;
}

// The avatar of a message: a rounded square in the speaker's colour with the role's initial; a person's
// shows their initials, or a figure for "You". speaker: lib/models.js speakerModel. size: 'sm' for a compact row.
export function SpeakerMark({ speaker: sp, badge }) {
  const hue = sp.person ? 'var(--person)' : sp.hue;
  const face = sp.container ? html`<${Icon} name="branch" />` : sp.person ? (sp.initials || html`<${Icon} name="person" />`) : sp.initials || String(sp.name || '?').charAt(0).toUpperCase();
  return html`<span class="msg-avatar" style=${'--hue: ' + hue} title=${sp.title} aria-hidden="true">${face}</span>`;
}

// Who, on the head line: the speaker's name in their colour (and who typed it for a person)
const speakerLabels = new Map(Object.entries({
  You: '你', Branch: '支线', Agent: '助手', agent: '助手', explorer: '调研', planner: '规划',
  reviewer: '评审', implementer: '实现', tester: '测试',
}));
export function SpeakerName({ speaker: sp }) {
  const hue = sp.person ? 'var(--person)' : sp.hue;
  return html`<span class="msg-name" style=${'--hue: ' + hue} title=${sp.title}>${speakerLabels.get(sp.name) || sp.name}</span>${sp.via ? html`<span class="msg-via">经 ${sp.via}</span>` : null}`;
}

// The one message row, used by the main thread, the sub thread and the Changes timeline (compact).
// model: {
//   speaker (speakerModel), eid, anchors:[ids], cont, compact, isNew, cls, time, timeTitle, timeIsMeta,
//   label:{text,tip} (the task or step the card belongs to, below the output unless labelInHead is set),
//   badge:{label,cls,title}, chips:[{label,cls,title,code}], headExtra (vnode),
//   title:{text, href, onOpen, tip} | null,
//   leadHtml (clamped text) | bodyHtml (full text) | body (vnode), quoteHtml (a quoted block), attach (vnode),
//   facts:[{k,v}], files, counts, foldMeta, kind:{label}, model (board entries),
//   stats (muted numbers in the head, after the time: 'sonnet-5-5 · 48s · $0.83'),
//   meta (a muted line of details, on hover), metaTip,
//   onOpen (the whole row opens the thread), onSelect (with onOpen: a click picks the row, a double click or its tool with act 'open' opens it), tools:[{icon, label, title, act, onClick}], children (vnode), attrs (extra DOM attributes) }
export function Message({ model: m, ctx }) {
  const open = expand.get(m.eid) === true;
  const [clamped, setClamped] = useState(false);
  const root = useRef(null);
  const text = useRef(null);

  // A long message shows its first lines; measure after every render and on resize
  const measure = () => {
    if (open || !text.current || !m.leadHtml) return;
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

  // A whole row can open its thread: not when the click was on a control, a form, text being selected, or a nested row (which has its own)
  const ownClick = (e) => e.defaultPrevented || e.target.closest('a, button, input, textarea, select, label, summary, .qc, .msg-text.is-clamped')
    || String(window.getSelection() || '') || e.target.closest('.msg') !== e.currentTarget;
  const onRow = m.onSelect || m.onOpen ? (e) => {
    if (ownClick(e)) return;
    (m.onSelect || m.onOpen)(e);
  } : null;
  const onRowDbl = m.onSelect && m.onOpen ? (e) => {
    if (e.defaultPrevented || e.target.closest('a, button, input, textarea, select, label, summary, .qc') || e.target.closest('.msg') !== e.currentTarget) return;
    const s = window.getSelection && window.getSelection();
    if (s) s.removeAllRanges();  // a double click selects a word; opening is what was meant
    m.onOpen(e);
  } : null;
  const sp = m.speaker;
  const hasMore = open || clamped;
  const t = m.title;
  const cls = cx(m.isNew && 'is-new', 'msg', m.cont && 'is-cont', (m.onOpen || m.onSelect) && 'is-clickable', m.onSelect && 'is-selectable', m.compact && 'is-compact', sp.person && 'is-person', m.cls,
    m.foldMeta && 'has-meta', open && 'is-open', hasMore && 'has-more', m.tools && m.tools.length && 'has-tools');
  const attrs = { ...(m.attrs || {}) };
  if (m.eid && !m.anchors) attrs.id = 'entry-' + m.eid;
  const idKey = m.copyId && m.eid ? m.eid : m.statKey || (sp.container ? sp.key : null);
  const timeEl = m.time ? html`<span class="msg-time" title=${m.timeTitle || null}>${m.time}</span>` : null;
  return html`<article class=${cls} data-eid=${m.eid || null} onClick=${onRow} onDblClick=${onRowDbl} ref=${root} style=${'--hue: ' + (sp.person ? 'var(--person)' : sp.hue) + (m.style ? '; ' + m.style : '')} ...${attrs}>
    ${(m.anchors || []).map((id, i) => html`<a key=${i} class="ac-anchor" id=${'entry-' + id}></a>`)}
    ${m.tools && m.tools.length ? html`<div class="msg-tools" role="toolbar" aria-label="Message actions">
      ${m.tools.map((x, i) => html`<button key=${i} type="button" class=${x.cls || null} aria-pressed=${x.pressed == null ? null : String(x.pressed)}
        data-act=${x.act || null} title=${x.title || x.label} aria-label=${x.title || x.label}
        onClick=${x.onClick}><${Icon} name=${x.icon} />${x.label ? html`<span>${x.label}</span>` : null}</button>`)}
    </div>` : null}
    <div class="msg-gutter">${m.cont ? (timeEl ? html`<span class="msg-time is-hover" title=${m.timeTitle || null}>${m.time}</span>` : null) : html`<${SpeakerMark} speaker=${sp} />`}</div>
    <div class="msg-main">
      <header class="msg-head">
        ${m.cont ? null : html`<${SpeakerName} speaker=${sp} />`}
        ${m.labelInHead && m.label ? html`<span class="msg-context" title=${m.label.tip || m.label.text}>${m.label.text}</span>` : null}
        ${m.kind ? html`<span class="msg-kind">${stateText(m.kind.label)}</span>` : null}
        ${m.cont ? null : timeEl}
        ${idKey || m.stats ? html`<span class="msg-stats">
          ${idKey ? html`<button type="button" class="msg-id" onClick=${() => ctx.copyText(idKey)} title="Copy item key">${idKey}</button>` : null}
          ${m.stats ? html`<span class="msg-stat-text">${m.stats}</span>` : null}
        </span>` : null}
        ${m.badge ? html`<span class=${cx('msg-badge', m.badge.cls)} title=${m.badge.title || null}>${m.badge.label}</span>` : null}
        ${(m.chips || []).map((c, i) => html`<span key=${i} class=${cx('msg-chip', c.cls)} data-field=${c.field || null} title=${c.tip || null}>${c.field ? c.label : stateText(c.label)}${c.code ? html` <code>${c.code}</code>` : null}</span>`)}
        ${m.headExtra || null}
      </header>
      ${t ? (t.href || t.onOpen
        ? html`<a class="msg-title is-link" href=${t.href || null} onClick=${t.onOpen ? (e) => { e.preventDefault(); t.onOpen(e); } : null} title=${t.tip || "Open this item's thread"}
            dangerouslySetInnerHTML=${raw(t.html || escapeText(t.text))}></a>`
        : html`<div class="msg-title" title=${t.tip || null} dangerouslySetInnerHTML=${raw(t.html || escapeText(t.text))}></div>`) : null}
      ${m.leadHtml !== undefined ? html`<div class=${cx('msg-text', !open && clamped && 'is-clamped')} ref=${text} onClick=${onText}
        dangerouslySetInnerHTML=${raw(m.leadHtml || '<div class="rich-empty">No summary.</div>')}></div>
      <button type="button" class="msg-more" onClick=${() => setOpen(!open)}>
        <span class="more">展开</span><span class="less">收起</span>
        ${m.counts ? html`<span class="cnt">${m.counts}</span>` : null}
        <${Icon} name="chev" />
      </button>` : null}
      ${m.bodyHtml ? html`<div class="msg-text is-full" dangerouslySetInnerHTML=${raw(m.bodyHtml)}></div>` : null}
      ${m.body || null}
      ${m.quoteHtml ? html`<div class="msg-quote" dangerouslySetInnerHTML=${raw(m.quoteHtml)}></div>` : null}
      ${(m.facts && m.facts.length) || (m.files && m.files.length) ? html`<div class="msg-meta">
        ${m.facts && m.facts.length ? html`<div class="msg-facts">${m.facts.map((f, i) => html`<span key=${i}>${f.k} <b>${f.v}</b></span>`)}</div>` : null}
        <${FileLinks} files=${m.files} cls="msg-files" ctx=${ctx} />
      </div>` : null}
      ${m.meta ? html`<div class="msg-details" title=${m.metaTip || null}>${m.meta}</div>` : null}
      ${m.label && !m.labelInHead ? html`<div class="msg-context" title=${m.label.tip || m.label.text}><${Icon} name="prompt" /><span>${m.label.text}</span></div>` : null}
      ${m.children || null}
      ${m.attach || null}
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
