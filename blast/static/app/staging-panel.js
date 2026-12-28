import { useState, useEffect, useRef } from 'preact/hooks';
import { html } from './html.js';
import { call, request, day } from './lib/request.js';

// Memory candidates waiting in staging (GET /api/memories/staging): a person reads one and promotes or
// drops it. Every string of a candidate is drawn as text. Writes take two clicks: open, then Confirm.

const STATUSES = ['pending', 'held', 'promoted', 'merged', 'dropped'];
const CATEGORIES = ['constraint', 'decision', 'postmortem', 'observation'];
const ALLOWED = { promote: ['pending', 'held', 'dropped'], drop: ['pending', 'held'] };

// What the model decided about this candidate, newest first, fills the form; else the candidate's own words.
function prefill(candidate, audits) {
  const found = [...audits].reverse().map(a => a.decision).filter(Boolean);
  const pick = key => found.find(d => d[key])?.[key];
  return {
    summary: pick('summary') ?? candidate.summary,
    category: pick('category') ?? candidate.category,
    index_line: pick('index_line') ?? candidate.summary,
  };
}

function Audit({ audit }) {
  const d = audit.decision;
  return html`<div class="stg-audit">
    <p class="mem-meta">
      <span>${day(audit.ts)}</span><span>${audit.state}</span>
      ${d ? html`<span class="mem-cat">${d.action}</span>` : null}
      ${d?.reason_code ? html`<code>${d.reason_code}</code>` : null}
      ${audit.trigger ? html`<span>by ${audit.trigger}</span>` : null}
      ${audit.model ? html`<span>${audit.model}</span>` : null}
    </p>
    ${d?.reason ? html`<p>${d.reason}</p>` : null}
    ${d?.summary ? html`<p>${d.summary}</p>` : null}
    ${(d?.evidence || []).map((e, i) => html`<p key=${i} class="stg-evidence">
      <span>${e.kind}</span> <code>${e.ref}</code> <q>${e.quote}</q></p>`)}
    ${audit.rejected ? html`<p class="stg-fail">Rejected: ${audit.rejected}</p>` : null}
    ${audit.error ? html`<p class="stg-fail">Error: ${audit.error}</p>` : null}
  </div>`;
}

function Detail({ detail }) {
  if (!detail || detail.loading) return html`<p class="ts-hint">Loading…</p>`;
  if (detail.error) return html`<p class="ts-err" role="alert">${detail.error}</p>`;
  const { candidate, audits } = detail;
  const source = Object.entries(candidate.source || {}).filter(([, v]) => v !== null && v !== '');
  const supersedes = candidate.proposed_supersedes || [];
  const excerpts = [['User', candidate.excerpt?.user], ['Transcript', candidate.excerpt?.transcript]].filter(([, v]) => v);
  return html`<div class="stg-detail">
    ${supersedes.length ? html`<p class="stg-note">Proposed to supersede <code>${supersedes.join(', ')}</code>.
      Promoting does not retire them.</p>` : null}
    <h4 class="st-title">Excerpt</h4>
    ${excerpts.length ? excerpts.map(([label, value]) => html`<div key=${label}><span class="ts-hint">${label}</span>
      <pre class="stg-excerpt" tabindex="0" aria-label=${label + ' excerpt'}>${value}</pre></div>`)
      : html`<p class="ts-hint">No excerpt.</p>`}
    <h4 class="st-title">Source</h4>
    <p class="mem-meta">${source.map(([k, v]) => html`<span key=${k}>${k}: <code>${String(v)}</code></span>`)}</p>
    <h4 class="st-title">Audit</h4>
    ${audits.length ? audits.map((a, i) => html`<${Audit} key=${a.run_id + i} audit=${a} />`)
      : html`<p class="ts-hint">No audit record for this candidate.</p>`}
  </div>`;
}

export function StagingPanel({ project, fetcher = request, onDecided }) {
  const base = '/api/memories/staging';
  const q = '?project=' + encodeURIComponent(project);
  const [status, setStatus] = useState('pending');
  const [task, setTask] = useState('');
  const [list, setList] = useState({ key: null });
  // Forms, details and busy rows live in a ref: a click right after typing must see the typed text,
  // and a second click must see the first one's request.
  const store = useRef({ forms: new Map(), details: new Map(), open: new Set(), busy: new Set(), seq: 0 }).current;
  const [, setTick] = useState(0);
  const redraw = () => setTick(n => n + 1);

  const key = status + '|' + task;
  const load = () => {
    const seq = ++store.seq;
    const url = base + q + '&status=' + status + (task ? '&task=' + encodeURIComponent(task) : '');
    return call(fetcher, url)
      .then(body => { if (seq === store.seq) setList({ key, rows: body.candidates, counts: body.counts }); })
      .catch(e => { if (seq === store.seq) setList(prev => ({ key, error: e.message, counts: prev.counts })); });
  };
  // The load of the filter shown now, for a request that finishes after the filter changed.
  const latest = useRef(load);
  latest.current = load;
  useEffect(() => { load(); }, [fetcher, q, status, task]);

  const fetchItem = (id) => call(fetcher, base + '/item' + q + '&id=' + encodeURIComponent(id));
  const loadDetail = (id) => {
    const entry = { loading: true };
    store.details.set(id, entry);
    redraw();
    return fetchItem(id)
      .then(body => { if (store.details.get(id) === entry) store.details.set(id, body); })
      .catch(e => { if (store.details.get(id) === entry) store.details.set(id, { error: e.message }); })
      .finally(redraw);
  };
  const toggle = (id) => {
    if (store.open.delete(id)) return redraw();
    store.open.add(id);
    loadDetail(id);
  };

  const openForm = (action, row) => {
    // `status` is what the person saw when the form opened; a form whose candidate left it must be reopened.
    const form = { action, row, status: row.status, stale: false, error: '', focus: true,
      loading: action === 'promote', reason: '' };
    store.forms.set(row.id, form);
    redraw();
    if (action !== 'promote') return;
    fetchItem(row.id)
      .then(body => Object.assign(form, prefill(body.candidate, body.audits)))
      .catch(e => Object.assign(form, prefill(row, []), { error: e.message }))
      .finally(() => { form.loading = false; redraw(); });
  };
  const closeForm = (id) => { store.forms.delete(id); redraw(); };

  const isStale = (form, row) => form.stale || row.status !== form.status;

  const submit = async (row) => {
    const form = store.forms.get(row.id);
    if (!form || form.loading || store.busy.has(row.id) || isStale(form, row)) return;
    if (form.action === 'drop' && !form.reason.trim()) {
      form.error = 'Enter a reason to drop this candidate.';
      return redraw();
    }
    const fields = form.action === 'drop' ? { reason: form.reason }
      : { summary: form.summary, category: form.category, index_line: form.index_line };
    store.busy.add(row.id);
    form.error = '';
    redraw();
    try {
      await call(fetcher, base + '/' + form.action + q, { id: row.id, status: form.status, ...fields });
      store.forms.delete(row.id);
      onDecided?.();
      await latest.current();
      if (store.open.has(row.id)) loadDetail(row.id);
    } catch (e) {
      form.error = e.message;
      if (e.status === 409) {
        // Keep the form in view with the status the candidate has now, even if the filter no longer lists it.
        const current = await fetchItem(row.id).then(body => body.candidate).catch(() => null);
        form.stale = current?.status !== form.status;
        if (current) form.row = current;
        form.pinned = true;
        await latest.current();
        if (store.open.has(row.id)) loadDetail(row.id);
      }
    } finally {
      store.busy.delete(row.id);
      redraw();
    }
  };

  const formView = (row, form, busy) => {
    const field = (name) => ({
      'class': 'ts-input', disabled: busy, value: form[name],
      onInput: e => { form[name] = e.currentTarget.value; redraw(); },
    });
    const first = el => { if (el && form.focus) { form.focus = false; el.focus(); } };
    const drop = form.action === 'drop';
    const allowed = ALLOWED[form.action].includes(row.status);
    const stale = !busy && isStale(form, row);
    return html`<div class="stg-form">
      ${form.loading ? html`<p class="ts-hint">Loading…</p>`
      : drop ? html`<label>Reason
          <textarea ref=${first} rows="2" aria-label="Reason" ...${field('reason')}></textarea></label>`
      : html`
        <label>Summary <textarea ref=${first} rows="3" aria-label="Summary" ...${field('summary')}></textarea></label>
        <label>Category <select aria-label="Category" ...${field('category')} onChange=${field('category').onInput}>
          ${[...new Set([...CATEGORIES, form.category])].map(c => html`<option key=${c} value=${c}>${c}</option>`)}
        </select></label>
        <label>Index line <input type="text" aria-label="Index line" ...${field('index_line')} /></label>`}
      ${form.error ? html`<p class="ts-err" role="alert">${form.error}</p>` : null}
      ${stale ? html`<p class="stg-note">This candidate changed, or its status cannot be read. Cancel and reopen the form to continue.</p>` : null}
      ${allowed ? null : html`<p class="stg-note">A ${row.status} candidate cannot be ${drop ? 'dropped' : 'promoted'}.</p>`}
      <div class="mem-acts">
        <button type="button" class=${'ts-input' + (drop ? ' mem-danger' : '')} disabled=${busy || form.loading || stale || !allowed}
          onClick=${() => submit(row)}>${drop ? 'Confirm drop' : 'Confirm promote'}</button>
        <button type="button" class="ts-input" disabled=${busy} onClick=${() => closeForm(row.id)}>Cancel</button>
      </div>
    </div>`;
  };

  const rowView = (row) => {
    const form = store.forms.get(row.id);
    const busy = store.busy.has(row.id);
    const open = store.open.has(row.id);
    return html`<li key=${row.id} class="mem-row">
      <div class="mem-body">
        <p class="mem-summary">${row.summary}</p>
        <p class="mem-meta">
          <span class="stg-status">${row.status}</span>
          <code>${row.id}</code>
          ${row.category ? html`<span class="mem-cat">${row.category}</span>` : null}
          <span>${day(row.created)}</span>
          ${row.source?.task ? html`<span>${' ' + row.source.task + ' '}</span>` : null}
          ${row.source?.role ? html`<span>${row.source.role}</span>` : null}
          ${(row.tags || []).map(t => html`<span key=${t} class="mem-tag">#${t}</span>`)}
        </p>
        ${row.reason ? html`<p class="stg-reason">${row.reason}</p>` : null}
        <button type="button" class="stg-toggle" aria-expanded=${String(open)} onClick=${() => toggle(row.id)}>
          ${open ? '▾ Hide details' : '▸ Show details'}</button>
      </div>
      ${form ? null : html`<div class="mem-acts">
        ${ALLOWED.promote.includes(row.status) ? html`<button type="button" class="ts-input" disabled=${busy}
          onClick=${() => openForm('promote', row)}>Promote</button>` : null}
        ${ALLOWED.drop.includes(row.status) ? html`<button type="button" class="ts-input" disabled=${busy}
          onClick=${() => openForm('drop', row)}>Drop</button>` : null}
      </div>`}
      ${form ? formView(row, form, busy) : null}
      ${open ? html`<${Detail} detail=${store.details.get(row.id)} />` : null}
    </li>`;
  };

  const counts = list.counts;
  const count = (name) => !counts ? '…'
    : name === 'all' ? STATUSES.reduce((n, s) => n + (counts[s] || 0), 0) : counts[name] || 0;
  const current = list.key === key;
  let rows = current && list.rows ? list.rows : [];
  const pinned = [...store.forms.values()].filter(f => f.pinned && !rows.some(r => r.id === f.row.id)).map(f => f.row);
  rows = [...pinned, ...rows];

  return html`<section class="ts st mem stg" aria-label="Memory candidates">
    <h3 class="st-heading">Memory candidates</h3>
    <p class="ts-hint">Promote writes a candidate to long-term memory; drop rejects it. Both ask for a second click.</p>
    <div class="mem-bar">
      <div class="mem-filter" role="group" aria-label="Filter candidates by status">
        ${[...STATUSES, 'all'].map(name => html`<button type="button" key=${name}
          class=${'ts-input' + (status === name ? ' is-on' : '')} aria-pressed=${String(status === name)}
          onClick=${() => status === name ? load() : setStatus(name)}>${name} (${count(name)})</button>`)}
      </div>
      <span class="mem-spacer"></span>
      <input class="ts-input mem-reason" type="text" aria-label="Task filter" placeholder="Task, e.g. t12"
        value=${task} onChange=${e => setTask(e.currentTarget.value.trim())} />
    </div>
    ${current && list.error ? html`<p class="ts-err" role="alert">${list.error}</p>` : null}
    ${rows.length ? html`<ul class="mem-list">${rows.map(rowView)}</ul>` : null}
    ${!current ? html`<p class="ts-hint mem-empty">Loading…</p>`
      : !rows.length && !list.error ? html`<p class="ts-hint mem-empty">No candidates for this filter.</p>` : null}
  </section>`;
}
