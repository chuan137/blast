// Audit view: how the selected task runs (its settings).
//
// task: the selected task (see task-settings.js); onConfig(change) saves one setting
import { html } from './html.js';
import { TaskSettings } from './task-settings.js';

export function Audit({ task, onConfig }) {
  if (!task) return html`<div class="px-2 meta">No task selected.</div>`;
  return html`<${TaskSettings} task=${task} onConfig=${onConfig} />`;
}
