import { useState } from 'preact/hooks';
import { html } from './html.js';

export function PolicyCard({ taskId, request, ctx, onOpen }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const decide = async (choice) => {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await ctx.decidePolicy(taskId, request.id, choice);
    } catch (e) {
      setError(e.message || 'Could not save your decision');
    } finally {
      setBusy(false);
    }
  };
  return html`<section class="policy-card" data-policy=${request.id} data-kind="policy">
    <div class="policy-meta">
      <strong>权限请求</strong>
      ${onOpen ? html`<button class="msg-btn" onClick=${onOpen}>${taskId} / ${request.item}</button>` : null}
      <span>${[request.role, request.model, request.started].filter(Boolean).join(' · ')}</span>
    </div>
    <div>读取 <code dir="ltr">${request.resource}</code></div>
    <div class="policy-reason">${request.reason}</div>
    <small title=${request.digest}>仅限此文件版本 · ${request.digest.slice(0, 12)}</small>
    ${request.status === 'pending' ? html`<div class="policy-actions">
      <button class="msg-btn" disabled=${busy} onClick=${() => decide('once')}>允许一次</button>
      <button class="msg-btn" disabled=${busy} onClick=${() => decide('run')}>本次运行允许</button>
      <button class="msg-btn" disabled=${busy} onClick=${() => decide('deny')}>拒绝</button>
    </div>` : html`<strong>${request.status}</strong>`}
    ${error && request.status === 'pending' ? html`<div role="alert" class="qc-err">${error}</div>` : null}
  </section>`;
}
