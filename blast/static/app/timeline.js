// Timeline view: the task's entries as a list of jump links, grouped under a heading.
//
// group: { title, count, rows: [{ id, kind, headHtml, author }] }
// headHtml is the entry's first line as inline-rendered HTML (bold, code, links).
import { MeetingCard } from './rooms.js';
import { html } from './html.js';

export function Timeline({ groups, onJump }) {
  return groups.map((g) => html`
    <section class="tl-turn" key=${g.title}>
      <div class="tl-head"><b>${g.title}</b><span>${g.count}${g.count === 1 ? ' entry' : ' entries'}</span></div>
      ${g.rows.map((r) => r.meeting ? html`<${MeetingCard} key=${r.id} model=${r.meeting} />` : html`
        <div key=${r.id} class="nav-item" onClick=${() => onJump(r.id)}>
          <span class="tl-kind">${r.kind}</span>
          <span class="label text-[var(--text-main)]" dangerouslySetInnerHTML=${{ __html: r.headHtml }}></span>
          <span class="aside">${r.author}</span>
        </div>`)}
    </section>`);
}
