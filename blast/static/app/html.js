// JSX-free templating: html`<div class=${cls}>${child}</div>`
import { h } from 'preact';
import htm from 'htm';

export const html = htm.bind(h);
