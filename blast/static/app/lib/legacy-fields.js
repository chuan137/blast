// Field names of board records written without a form schema. This is the only place the dashboard
// knows a field by its name; it applies only to a field object that has no `type` (a served schema
// always has one).

// What the schema would have said. `hidden` (legacy only): not listed in the Output panel.
// `outcome`: the badge tone per value. `rank`: which result a timeline row shows first (0: the core one).
// `rowPass`: values a timeline row also marks as passed.
const FIELDS = {
  verdict: { type: 'choice', rank: 0, outcome: { pass: 'pass', fail: 'fail' }, halts: ['fail'] },
  recommendation: { type: 'choice', display: 'hidden', rank: 1, outcome: { rework: 'warn', stop: 'warn' }, rowPass: ['proceed'], halts: ['rework', 'stop'] },
  changed_mind: { type: 'choice', tones: { yes: 'warn', no: '' } },
  findings: { display: 'body' },
  stance: { display: 'compact' },
  decision: { display: 'compact' },
  tests: { display: 'compact' },
  test_stats: { display: 'compact', summary_of: 'tests' },
  scope: { display: 'hidden' },
  pr: { type: 'ref', kind: 'pr' },
};
// Form fields without `fill` that never made a human item a form card.
const NOT_ASKED = ['lang'];

const own = (name) => Object.hasOwn(FIELDS, name) ? FIELDS[name] : {};

export const asField = (f) => typeof f === 'string' ? { name: f } : f;
// `f` as given when it has a schema type, else with the legacy properties of its name filled in.
export const withLegacy = (f) => { const g = asField(f); return g.type ? g : { ...own(g.name), ...g }; };
export const legacyEntry = (name) => own(name);
export const legacySummaryTarget = (name) => Object.values(FIELDS).some((d) => d.summary_of === name);
export const legacyHalts = (values) => Object.entries(FIELDS).some(([name, d]) => (d.halts || []).includes(values[name]));
export const legacyAsksPerson = (f) => (f.fill || 'person') === 'person' && !NOT_ASKED.includes(f.name);
// The field a thread's result came from when the server sent no `thread_verdict_field`.
export const LEGACY_RESULT_FIELD = { name: 'verdict' };
// The directors of a snapshot that carries no fleet metadata (no `director_roles`): the coding fleet's.
export const LEGACY_DIRECTORS = ['planner', 'chair'];
// The roles of a project whose fleet the server did not describe: the coding fleet's.
export const LEGACY_ROLES = ['planner', 'explorer', 'implementer', 'tester', 'reviewer', 'chair', 'discussant'];
