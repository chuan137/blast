import { html } from './html.js';

const svg = (cls, ...paths) =>
  html`<svg class=${cls} viewBox="0 0 24 24">${paths.map((d) => html`<path d=${d} />`)}</svg>`;

const PATHS = {
  file: ['M13.5 3.5H7a2 2 0 00-2 2v13a2 2 0 002 2h10a2 2 0 002-2V9z', 'M13.5 3.5V9H19'],
  edit: ['M12 20.5h8', 'M16.5 4.5a2.1 2.1 0 013 3L8 19l-4 1 1-4z'],
  next: ['M5 12h13', 'M13 7l5 5-5 5'],
  check: ['M5 12.5l4.5 4.5L19 7.5'],
  halt: ['M8.5 3.5h7l5 5v7l-5 5h-7l-5-5v-7z', 'M12 8v4.5M12 15.8v.2'],
  plus: ['M12 5v14M5 12h14'],
  reopen: ['M4 5v5h5', 'M5 15a7.5 7.5 0 102-7.8L4 10'],
  chev: ['M7 10l5 5 5-5'],
  person: ['M12 12a3.5 3.5 0 100-7 3.5 3.5 0 000 7z', 'M5.5 19.5a6.5 6.5 0 0113 0'],
  copy: ['M9 9h9a1.5 1.5 0 011.5 1.5v9A1.5 1.5 0 0118 21H9a1.5 1.5 0 01-1.5-1.5v-9A1.5 1.5 0 019 9z', 'M5.5 15H5a1.5 1.5 0 01-1.5-1.5v-9A1.5 1.5 0 015 3h9a1.5 1.5 0 011.5 1.5V5'],
  branch: ['M7 8.5v7', 'M7 8.5a2.5 2.5 0 100-5 2.5 2.5 0 000 5z', 'M7 20.5a2.5 2.5 0 100-5 2.5 2.5 0 000 5z', 'M17 11.5a2.5 2.5 0 100-5 2.5 2.5 0 000 5z', 'M17 11.5c0 3.5-4 4-10 4'],
  reply: ['M9 14l-5-5 5-5', 'M4 9h10a6 6 0 016 6v4'],
  at: ['M12 15a3 3 0 100-6 3 3 0 000 6z', 'M15 12v1.5a2.5 2.5 0 005 0V12a8 8 0 10-4.2 7'],
  quote: ['M10 11H6a1 1 0 01-1-1V7a1 1 0 011-1h3a1 1 0 011 1v6c0 2.5-1.5 4-4 4.5', 'M19 11h-4a1 1 0 01-1-1V7a1 1 0 011-1h3a1 1 0 011 1v6c0 2.5-1.5 4-4 4.5'],
  help: ['M9.5 9a2.5 2.5 0 114 2c-.9.7-1.5 1.2-1.5 2.5', 'M12 17v.2'],
  prompt: ['M4 17l6-5-6-5', 'M12 19h8'],
  messages: ['M5 4.5h14A1.5 1.5 0 0120.5 6v9a1.5 1.5 0 01-1.5 1.5h-8.5L6 20v-3.5H5A1.5 1.5 0 013.5 15V6A1.5 1.5 0 015 4.5z', 'M8 9.5h8M8 12.5h5'],
};

export function Icon({ name, class: cls }) {
  if (name === 'dots') return html`<span class="dots"><i></i><i></i><i></i></span>`;
  if (name === 'dot') return html`<span class="evt-dot"></span>`;
  return svg(cls || null, ...PATHS[name]);
}
