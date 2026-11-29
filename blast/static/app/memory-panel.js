import { useState, useEffect, useCallback } from 'preact/hooks';
import { html } from './html.js';

// The project's active long-term memories (GET /api/memories): edit one (replace) or retire one or many.
// A memory is "possibly stale" when a file it names changed since the commit it was written at.

async function call(fetcher, url, payload) {
  const options = payload === undefined ? undefined : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  };
  const response = await fetcher(url, options);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.error || 'Request failed (' + response.status + ')');
  return body;
}

const request = (...args) => fetch(...args);
const day = (ts) => ts ? new Date(ts * 1000).toISOString().slice(0, 10) : '';

export function MemoryPanel({ project, fetcher = request }) {
  const q = '?project=' + encodeURIComponent(project);
  const [memories, setMemories] = useState(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [onlyStale, setOnlyStale] = useState(false);
  const [selected, setSelected] = useState(() => new Set());
  const [editing, setEditing] = useState(null); // {id, text}
  const [armed, setArmed] = useState(null);     // id, or 'bulk': the retire waiting for its confirming click
  const [reason, setReason] = useState('');

  const load = useCallback(() => call(fetcher, '/api/memories' + q).then(body => {
    setMemories(body.memories);
    const live = new Set(body.memories.map(m => m.id));
    setSelected(prev => new Set([...prev].filter(id => live.has(id))));
  }).catch(e => setError(e.message)), [fetcher, q]);
  useEffect(() => { load(); }, [load]);

  const run = (work) => {
    setBusy(true);
    setError('');
    return work().catch(e => setError(e.message)).finally(() => { setBusy(false); setArmed(null); return load(); });
  };
  const retire = (ids) => run(async () => {
    const res = await call(fetcher, '/api/memories/retire' + q, { ids, reason: reason.trim() || 'retired from the dashboard' });
    const failed = Object.entries(res.errors || {});
    if (failed.length) setError(failed.map(([id, msg]) => id + ': ' + msg).join('\n'));
    setSelected(new Set());
  });
  const replace = () => run(async () => {
    await call(fetcher, '/api/memories/replace' + q, { id: editing.id, summary: editing.text });
    setEditing(null);
  });

  if (!memories) return html`<section class="ts st mem" aria-label="Long-term memory">
    <h3 class="st-heading">Long-term memory</h3>
    ${error ? html`<p class="ts-err" role="alert">${error}</p>` : html`<p class="ts-hint">Loading…</p>`}
  </section>`;

  const stale = memories.filter(m => m.stale);
  const shown = onlyStale ? stale : memories;
  const allShown = shown.length > 0 && shown.every(m => selected.has(m.id));
  const toggle = (id) => setSelected(prev => {
    const next = new Set(prev);
    next.has(id) ? next.delete(id) : next.add(id);
    return next;
  });
  const toggleAll = () => setSelected(allShown ? new Set() : new Set(shown.map(m => m.id)));

  const row = (m) => {
    const isEditing = editing?.id === m.id;
    return html`<li key=${m.id} class=${'mem-row' + (m.stale ? ' is-stale' : '') + (selected.has(m.id) ? ' is-selected' : '')}>
      <input type="checkbox" class="mem-check" aria-label=${'Select ' + m.id} checked=${selected.has(m.id)}
        disabled=${busy} onChange=${() => toggle(m.id)} />
      <div class="mem-body">
        ${isEditing
          ? html`<textarea class="ts-input mem-edit" aria-label=${'Edit ' + m.id} rows="3" disabled=${busy}
              value=${editing.text} onInput=${e => setEditing({ id: m.id, text: e.currentTarget.value })}></textarea>`
          : html`<p class="mem-summary">${m.summary}</p>`}
        <p class="mem-meta">
          <code>${m.id}</code>
          ${m.category ? html`<span class="mem-cat">${m.category}</span>` : null}
          <span>${day(m.timestamp)}</span>
          ${m.task ? html`<span>${m.task}</span>` : null}
          ${m.repo ? html`<span>${m.repo}</span>` : null}
          ${(m.tags || []).map(t => html`<span key=${t} class="mem-tag">#${t}</span>`)}
        </p>
        ${m.stale ? html`<p class="mem-stale" title=${'changed since ' + (m.stale.commit || '').slice(0, 10)}>
          Possibly stale: ${m.stale.changed_paths.join(', ')} changed</p>` : null}
      </div>
      <div class="mem-acts">
        ${isEditing ? html`
          <button type="button" class="ts-input" disabled=${busy || !editing.text.trim() || editing.text.trim() === m.summary}
            onClick=${replace}>Save</button>
          <button type="button" class="ts-input" disabled=${busy} onClick=${() => setEditing(null)}>Cancel</button>`
        : armed === m.id ? html`
          <button type="button" class="ts-input mem-danger" disabled=${busy} onClick=${() => retire([m.id])}>Confirm retire</button>
          <button type="button" class="ts-input" disabled=${busy} onClick=${() => setArmed(null)}>Cancel</button>`
        : html`
          <button type="button" class="ts-input" disabled=${busy} onClick=${() => { setArmed(null); setEditing({ id: m.id, text: m.summary }); }}>Edit</button>
          <button type="button" class="ts-input" disabled=${busy} onClick=${() => setArmed(m.id)}>Retire</button>`}
      </div>
    </li>`;
  };

  return html`<section class="ts st mem" aria-label="Long-term memory">
    <h3 class="st-heading">Long-term memory · ${memories.length} active${stale.length ? html`, <span class="mem-stale-count">${stale.length} possibly stale</span>` : null}</h3>
    <p class="ts-hint">Edit writes a new memory that supersedes the old one; retire marks a memory as no longer true. Nothing is deleted from the log.</p>
    <div class="mem-bar">
      <label class="mem-all"><input type="checkbox" aria-label="Select all shown" checked=${allShown}
        disabled=${busy || !shown.length} onChange=${toggleAll} /> All</label>
      <div class="mem-filter" role="group" aria-label="Filter memories">
        <button type="button" class=${'ts-input' + (!onlyStale ? ' is-on' : '')} aria-pressed=${!onlyStale} onClick=${() => setOnlyStale(false)}>All (${memories.length})</button>
        <button type="button" class=${'ts-input' + (onlyStale ? ' is-on' : '')} aria-pressed=${onlyStale} onClick=${() => setOnlyStale(true)}>Possibly stale (${stale.length})</button>
      </div>
      <button type="button" class="ts-input" disabled=${busy || !stale.length}
        onClick=${() => setSelected(new Set(stale.map(m => m.id)))}>Select stale</button>
      <span class="mem-spacer"></span>
      ${selected.size ? html`
        <input class="ts-input mem-reason" aria-label="Retire reason" placeholder="Reason (optional)" disabled=${busy}
          value=${reason} onInput=${e => setReason(e.currentTarget.value)} />
        ${armed === 'bulk'
          ? html`<button type="button" class="ts-input mem-danger" disabled=${busy} onClick=${() => retire([...selected])}>Confirm retire ${selected.size}</button>
                 <button type="button" class="ts-input" disabled=${busy} onClick=${() => setArmed(null)}>Cancel</button>`
          : html`<button type="button" class="ts-input" disabled=${busy} onClick=${() => setArmed('bulk')}>Retire selected (${selected.size})</button>`}`
        : null}
    </div>
    ${error ? html`<p class="ts-err mem-err" role="alert">${error}</p>` : null}
    ${shown.length
      ? html`<ul class="mem-list">${shown.map(row)}</ul>`
      : html`<p class="ts-hint mem-empty">${onlyStale ? 'No possibly stale memories.' : 'No memories for this project yet.'}</p>`}
  </section>`;
}
