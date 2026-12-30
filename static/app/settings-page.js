import { useState, useEffect, useLayoutEffect, useRef } from 'preact/hooks';
import { html } from './html.js';
import { MemoryPanel } from './memory-panel.js';
import { StagingPanel } from './staging-panel.js';
import { expand } from './store.js';

import { LEGACY_ROLES } from './lib/legacy-fields.js';
const CUSTOM_VALUE = '__custom__';
const CLAUDE_ALIASES = ['haiku', 'sonnet', 'opus'];
const CLAUDE_FULL_RE = /^claude-[a-z0-9][a-z0-9._-]*(?:\[[a-z0-9]+\])?$/;
const CUSTOM_MODEL_RE = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}(?:\[[a-z0-9]+\])?$/;
const BARE_ALIASES = new Set(['haiku', 'sonnet', 'opus', 'codex', 'copilot', 'codex-srt']);
const modelLabel = (model) => model.replace(/^(codex|copilot):/, '');
const isProxyModel = (model) => !BARE_ALIASES.has(model)
  && !model.startsWith('codex:') && !model.startsWith('copilot:') && !model.startsWith('codex-srt:')
  && CUSTOM_MODEL_RE.test(model);
const resolveAlias = (model, catalog) => catalog?.aliases?.[model] || null;
const optionLabel = (value, catalog) => {
  if (value === 'copilot:auto') return 'copilot';
  if (value === 'codex') {
    const resolved = resolveAlias('codex', catalog);
    return resolved ? 'codex (' + modelLabel(resolved) + ')' : 'codex';
  }
  if (CLAUDE_ALIASES.includes(value)) {
    const resolved = resolveAlias(value, catalog);
    return resolved ? value + ' (' + resolved + ')' : value;
  }
  return modelLabel(value);
};
// Keep only compact tier/runtime choices; backend picks the best concrete model at launch.
const expandModels = (choices) => {
  if (choices.delete('copilot')) choices.add('copilot:auto');
  return choices;
};
const modelOptions = (choices, refuse = () => null, catalog = null) => [
  ...Array.from(choices, (value) => html`<option key=${value} value=${value}
      disabled=${Boolean(refuse(value))} title=${refuse(value) || undefined}>${optionLabel(value, catalog)}</option>`),
  html`<option key=${CUSTOM_VALUE} value=${CUSTOM_VALUE}>Custom model…</option>`,
];

const request = (...args) => fetch(...args);

const runtimeOf = (model) => ['codex', 'copilot'].includes(model.split(':')[0]) ? model.split(':')[0] : 'claude';
// Why `model` cannot run this role under SRT (server verdict per runtime, plus alias/full/proxy check).
const srtRefusal = (info, model, catalog) => {
  const effective = resolveAlias(model, catalog) || model;
  const rtRefusal = info.runtimes[runtimeOf(effective)];
  if (rtRefusal) return rtRefusal;
  const named = CLAUDE_ALIASES.includes(effective)
    || CLAUDE_FULL_RE.test(effective)
    || (effective.startsWith('codex:') && effective.length > 6 && CUSTOM_MODEL_RE.test(effective.slice(6)))
    || (Boolean(catalog?.has_claude_proxy) && isProxyModel(effective));
  return named ? null : 'SRT needs a full model name, not the alias ' + model;
};

async function readSettings(fetcher, url, payload) {
  const options = payload === undefined ? undefined : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  };
  const response = await fetcher(url, options);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.error || (options ? 'Could not save settings' : 'Could not load settings'));
  return body;
}

export function SettingsPage(props) {
  if (!props.project) return html`<p class="ts-hint">Select a project to view its settings.</p>`;
  return html`<${SettingsTabs} key=${props.project} ...${props} />`;
}

const SANDBOX_WORDS = { on: 'On', off: 'Off', unsupported: 'Unsupported' };

// Read-only: every verdict comes from the server, this only words it. `version` bumps re-read it.
function SandboxMatrix({ project, fetcher, version }) {
  const [view, setView] = useState(null);
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    readSettings(fetcher, '/api/projects/sandbox?project=' + encodeURIComponent(project))
      .then(matrix => {
        if (!Array.isArray(matrix.models) || !Array.isArray(matrix.roles)) throw new Error('Could not load the sandbox matrix');
        if (active) { setView(matrix); setError(''); }
      })
      .catch(e => { if (active) { setView(null); setError(e.message); } });
    return () => { active = false; };
  }, [fetcher, project, version]);
  const cell = c => html`<td key=${c.model} data-model=${c.model} title=${c.reason || undefined}
      class=${[c.sandbox === 'unsupported' ? 'is-unsupported' : '', c.allowed ? '' : 'is-disallowed'].join(' ').trim()}>
      <div>Sandbox: ${SANDBOX_WORDS[c.sandbox] ?? c.sandbox}</div>
      <div>${c.learning ? 'Learning' : 'No learning'}</div>
      ${c.allowed ? null : html`<div>Not allowed for role</div>`}
    </td>`;
  return html`<section class="st-section" aria-labelledby="st-sandbox">
    <details class="st-details">
      <summary id="st-sandbox" class="st-title">Sandbox matrix</summary>
      ${error ? html`<p class="ts-err" role="alert">${error}</p>`
        : !view ? html`<p class="ts-hint">Loading…</p>`
        : html`<p class="ts-hint">Read-only. Hover an unsupported cell to see why.</p>
          <div class="st-table-wrap" role="region" aria-labelledby="st-sandbox" tabindex="0">
            <table class="st-roles st-matrix" aria-labelledby="st-sandbox">
              <thead><tr><th scope="col">Role</th>${view.models.map(model => html`<th scope="col" key=${model}>${model}</th>`)}</tr></thead>
              <tbody>${view.roles.map(row => html`<tr key=${row.role}><th scope="row">${row.role}</th>${row.cells.map(cell)}</tr>`)}</tbody>
            </table>
          </div>`}
    </details>
  </section>`;
}

const TABS = [['project', 'Project settings'], ['memory', 'Long-term memory']];

// Project settings stay mounted while hidden so unsaved edits survive a tab switch.
function SettingsTabs(props) {
  const [tab, setTab] = useState(() => expand.peek('settings-tab') === 'memory' ? 'memory' : 'project');
  const [decided, setDecided] = useState(0);
  const pick = (key) => { expand.set('settings-tab', key); setTab(key); };
  return html`<div class="st-tabs" role="tablist">${TABS.map(([key, label]) => html`<button type="button" role="tab"
      key=${key} data-tab=${key} aria-selected=${String(tab === key)} class=${'rt-tab' + (tab === key ? ' is-active' : '')}
      onClick=${() => pick(key)}>${label}</button>`)}</div>
    <div role="tabpanel" hidden=${tab !== 'project'}><${ProjectSettings} ...${props} /></div>
    ${tab === 'memory' ? html`<div role="tabpanel">
      <${StagingPanel} project=${props.project} fetcher=${props.fetcher} onDecided=${() => setDecided(n => n + 1)} />
      <${MemoryPanel} project=${props.project} fetcher=${props.fetcher} version=${decided} />
    </div>` : null}`;
}

function ProjectSettings({ project, registerSettingsSave, fetcher = request }) {
  const [defaults, setDefaults] = useState(null);
  const [saved, setSaved] = useState(null);
  const [fleetInfo, setFleetInfo] = useState(null);
  const [fleetSaves, setFleetSaves] = useState(0);
  const [srt, setSrt] = useState(null);
  const [patch, setPatch] = useState({});
  const [customDrafts, setCustomDrafts] = useState({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = useRef(null);
  const url = '/api/projects/config?project=' + encodeURIComponent(project);
  const fleetUrl = '/api/projects/fleet?project=' + encodeURIComponent(project);
  const srtUrl = '/api/projects/srt?project=' + encodeURIComponent(project);
  useEffect(() => {
    let active = true;
    Promise.all([
      readSettings(fetcher, '/api/settings'),
      readSettings(fetcher, url),
      readSettings(fetcher, fleetUrl).catch(() => null),
      readSettings(fetcher, srtUrl).catch(() => null),
    ]).then(([global, current, fl, isolation]) => {
      if (active) { setDefaults(global); setSaved(current); setFleetInfo(fl); setSrt(isolation); }
    }).catch(e => { if (active) setError(e.message); });
    return () => { active = false; };
  }, [fetcher, url, fleetUrl, srtUrl]);

  const changed = Object.keys(patch).length > 0;
  const save = () => {
    if (pending.current) return pending.current;
    if (!changed) return Promise.resolve(true);
    if (patch.max_running != null && (!Number.isSafeInteger(patch.max_running) || patch.max_running < 1)) {
      setError('Enter a positive whole number for maximum concurrent runs.');
      return Promise.resolve(false);
    }
    setBusy(true);
    setError('');
    pending.current = readSettings(fetcher, url, patch).then(async current => {
      setSaved(current);
      setPatch({});
      setCustomDrafts({});
      if (Object.hasOwn(patch, 'fleet')) {
        setFleetSaves(count => count + 1);
        const fl = await readSettings(fetcher, fleetUrl).catch(() => null);
        if (fl) setFleetInfo(fl);
      }
      if (Object.hasOwn(patch, 'fleet') || Object.hasOwn(patch, 'srt')) {
        if (Object.hasOwn(patch, 'srt')) setFleetSaves(count => count + 1);
        setSrt(await readSettings(fetcher, srtUrl).catch(() => null));
      }
      return true;
    }).catch(e => {
      setError(e.message);
      return false;
    }).finally(() => { pending.current = null; setBusy(false); });
    return pending.current;
  };
  useLayoutEffect(() => {
    registerSettingsSave?.(save);
    return () => registerSettingsSave?.(null);
  });

  if (!saved || !defaults) return error ? html`<p class="ts-err" role="alert">${error}</p>` : html`<p class="ts-hint">Loading…</p>`;
  const rows = Object.fromEntries(defaults.keys.map(row => [row.key, row]));
  const stageRole = (field, role, value) => setPatch(previous => {
    const updates = { ...previous[field], [role]: value || null };
    if (value === (saved[field]?.[role] || '')) delete updates[role];
    const next = { ...previous, [field]: updates };
    if (!Object.keys(updates).length) delete next[field];
    return next;
  });
  const catalog = srt?.catalog || null;
  const srtInfo = role => srt?.roles?.[role];
  const srtChecked = role => patch.srt?.[role] ?? Boolean(srtInfo(role)?.enabled);
  const picked = (role) => (patch.models && Object.hasOwn(patch.models, role)
    ? patch.models[role] : saved.models?.[role]) || srtInfo(role)?.default_model || 'sonnet';
  const closeCustom = role => setCustomDrafts(previous => {
    if (!Object.hasOwn(previous, role)) return previous;
    const next = { ...previous };
    delete next[role];
    return next;
  });
  const roleModelList = (role) => fleetInfo?.fleet?.roles?.[role]?.models ?? rows['roles.' + role + '.model']?.choices ?? [];
  const stageSrt = (role, value) => {
    const info = srtInfo(role);
    setPatch(previous => {
      const updates = { ...previous.srt, [role]: value };
      if (value === Boolean(info?.enabled)) delete updates[role];
      const next = { ...previous, srt: updates };
      if (!Object.keys(updates).length) delete next.srt;
      return next;
    });
    if (value && info && !info.reason) {
      const current = picked(role);
      if (srtRefusal(info, current, catalog)) {
        const canCodex = Array.isArray(info.srt_runtimes) && info.srt_runtimes.includes('codex');
        if (canCodex && roleModelList(role).includes('codex') && !srtRefusal(info, 'codex', catalog)) {
          stageRole('models', role, 'codex');
        }
      }
    }
  };
  const srtBox = role => {
    const info = srtInfo(role);
    if (!info) return null;
    const checked = srtChecked(role);
    if (info.reason && !checked) {
      return html`<span class="st-srt-na" title=${info.reason}>—</span>`;
    }
    const explicit = patch.models && Object.hasOwn(patch.models, role)
      ? patch.models[role] || '' : saved.models?.[role] || '';
    const current = explicit || info.default_model || 'sonnet';
    const resolved = resolveAlias(current, catalog);
    const refusal = info.reason || srtRefusal(info, current, catalog);
    const codexOnly = !checked && Boolean(refusal)
      && Array.isArray(info.srt_runtimes) && info.srt_runtimes.length === 1 && info.srt_runtimes[0] === 'codex';
    return html`<input type="checkbox" aria-label=${'Project ' + role + ' SRT'} checked=${checked}
        disabled=${busy} title=${refusal || undefined}
        onChange=${e => stageSrt(role, e.currentTarget.checked)} />
      ${codexOnly ? html`<span class="ts-hint st-srt-tag" title=${refusal}>Codex only</span>` : null}
      ${checked && refusal ? html`<div class="ts-err">${refusal}</div>`
        : checked && !explicit && resolved ? html`<div class="ts-hint">→ ${modelLabel(resolved)}</div>` : null}`;
  };
  const roleSelect = (role, field, row) => {
    if (!row) return null;
    const value = patch[field] && Object.hasOwn(patch[field], role)
      ? patch[field][role] || '' : saved[field]?.[role] || '';
    const models = field === 'models';
    const choices = models
      ? expandModels(new Set(fleetInfo?.fleet?.roles?.[role]?.models ?? row.choices))
      : new Set(row.choices);
    const info = models && srtInfo(role);
    const isolated = Boolean(info) && srtChecked(role);
    if (value) choices.add(value);
    const refuse = isolated ? option => srtRefusal(info, option, catalog) : () => null;
    const label = field === 'models' ? 'model' : 'effort';
    const inherited = row.value ? 'Global default (' + modelLabel(row.value) + ')' : 'Runtime default';
    const customOpen = models && Object.hasOwn(customDrafts, role);
    const onSelect = e => {
      const next = e.currentTarget.value;
      if (models && next === CUSTOM_VALUE) {
        setCustomDrafts(previous => ({ ...previous, [role]: value || '' }));
        return;
      }
      if (models) closeCustom(role);
      stageRole(field, role, next);
    };
    const selectEl = html`<select class="ts-input" aria-label=${'Project ' + role + ' ' + label}
      disabled=${busy} value=${customOpen && !value ? CUSTOM_VALUE : value} onChange=${onSelect}>
      <option value="" disabled=${Boolean(isolated && srtRefusal(info, info.default_model || 'sonnet', catalog))}>${inherited}</option>
      ${models ? modelOptions(choices, refuse, catalog) : Array.from(choices, option => html`<option key=${option} value=${option}>${option}</option>`)}
    </select>`;
    if (!customOpen) return selectEl;
    return html`${selectEl}<div class="st-custom-wrap">
      <input type="text" class="ts-input st-custom-model" aria-label=${'Project ' + role + ' custom model'}
        placeholder="claude-sonnet-latest[1m] / codex:gpt-6.3-astra" value=${customDrafts[role]} disabled=${busy}
        onInput=${e => {
          const text = e.currentTarget.value;
          setCustomDrafts(previous => ({ ...previous, [role]: text }));
          stageRole('models', role, text.trim());
        }} />
      <button type="button" class="ts-input st-custom-close" aria-label=${'Close custom ' + role + ' model'}
        disabled=${busy} onClick=${() => closeCustom(role)}>×</button>
    </div>`;
  };
  const languageNames = new Map([['zh', '中文'], ['en', 'English']]);
  const globalLanguage = rows.lang.value;
  const languages = new Map([['', 'Global default (' + (languageNames.get(globalLanguage) || globalLanguage) + ')'],
    ...languageNames]);
  const limit = Object.hasOwn(patch, 'max_running') ? patch.max_running : saved.max_running;
  const stageLimit = input => {
    const value = input.validity.badInput ? NaN : input.value === '' ? null : input.valueAsNumber;
    setPatch(previous => {
      const next = {...previous, max_running: value};
      if (value === (saved.max_running ?? null)) delete next.max_running;
      return next;
    });
  };
  if (saved.lang && !languages.has(saved.lang)) languages.set(saved.lang, saved.lang);
  const language = Object.hasOwn(patch, 'lang') ? patch.lang : saved.lang;
  const stageLanguage = value => setPatch(previous => {
    const next = { ...previous, lang: value || null };
    if (next.lang === saved.lang) delete next.lang;
    return next;
  });
  const fleetRoles = fleetInfo?.fleet?.roles ? Object.keys(fleetInfo.fleet.roles) : [];
  const roles = fleetRoles.length ? fleetRoles : LEGACY_ROLES;
  const availableFleets = Array.isArray(fleetInfo?.available_fleets) ? fleetInfo.available_fleets : [];
  const fleetValue = Object.hasOwn(patch, 'fleet') ? (patch.fleet || '') : (saved.fleet || '');
  const stageFleet = value => setPatch(previous => {
    const next = { ...previous, fleet: value || null };
    if ((next.fleet || '') === (saved.fleet || '')) delete next.fleet;
    return next;
  });
  return html`<form class="ts st" data-settings aria-label="Settings" onSubmit=${e => { e.preventDefault(); save(); }}>
    <h3 class="st-heading">Project settings · ${project}</h3>
    <p class="ts-hint"><code class="st-file">${saved.file}</code> overrides defaults from <code class="st-file">${defaults.file}</code>.</p>
    ${availableFleets.length > 1 || saved.fleet ? html`<section class="st-group" aria-label="Project fleet">
      <label class="ts-row"><span class="ts-info ts-label">Fleet plugin</span>
        <select class="ts-input" aria-label="Project fleet" disabled=${busy} value=${fleetValue}
          onChange=${e => stageFleet(e.currentTarget.value)}>
          <option value="">Default (coding)</option>
          ${availableFleets.map(name => html`<option key=${name} value=${name}>${name}</option>`)}
        </select></label>
    </section>` : null}
    <section class="st-section" aria-labelledby="st-roles">
      <h4 id="st-roles" class="st-title">Roles</h4>
      <div class="st-table-wrap" role="region" aria-labelledby="st-roles" tabindex="0">
        <table class="st-roles" aria-labelledby="st-roles">
          <thead><tr><th scope="col">Role</th><th scope="col">Model</th><th scope="col">Effort</th><th scope="col">SRT</th></tr></thead>
          <tbody>${roles.map(role => html`<tr key=${role}><th scope="row">${role}</th>
            <td>${roleSelect(role, 'models', rows['roles.' + role + '.model'])}</td>
            <td>${roleSelect(role, 'efforts', rows['roles.' + role + '.effort'])}</td>
            <td>${srtBox(role)}</td></tr>`)}</tbody>
        </table>
      </div>
    </section>
    <${SandboxMatrix} project=${project} fetcher=${fetcher} version=${fleetSaves} />
    <section class="st-group" aria-label="Project concurrency">
      <label class="ts-row"><span class="ts-info ts-label">Maximum concurrent runs</span>
        <input class="ts-input ts-num" aria-label="Maximum concurrent runs" type="number" min="1" step="1"
          value=${Number.isFinite(limit) ? limit : ''} placeholder="Unlimited" disabled=${busy}
          onInput=${e => stageLimit(e.currentTarget)} />
      </label>
    </section>
    <section class="st-group" aria-label="Project language">
      <label class="ts-row"><span class="ts-info ts-label">Default agent language</span>
        <select class="ts-input" aria-label="Default agent language" disabled=${busy} value=${language || ''}
          onChange=${e => stageLanguage(e.currentTarget.value)}>
          ${Array.from(languages, ([value, text]) => html`<option key=${value} value=${value}>${text}</option>`)}
        </select></label>
    </section>
    <div class="st-actions">
      ${error ? html`<div class="ts-err" role="alert">${error}</div>` : null}
      <button class="ts-input" type="submit" disabled=${busy || !changed}>${busy ? 'Saving…' : 'Save'}</button>
    </div>
  </form>`;
}
