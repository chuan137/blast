# Declarative Fleet Configuration Plan

**[DONE]**

代码依据：[blast/core/fleet.py](../../blast/core/fleet.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py)。

Implement [fleet-config.md](fleet-config.md) in independently verifiable phases. Keep existing fleet behavior and support legacy role Markdown during migration.

## Phase 1: Schema and loader contract

**[DONE]**

- Add versioned fleet and role YAML schemas, plus prompt-reference validation.
- Extend `blast/core/fleet.py` to load YAML role definitions, resolve prompt paths relative to their role file, compute prompt hashes, and include every referenced file in cache invalidation.
- Preserve role inheritance, fleet inheritance, project overlays, `FleetDef.to_dict()`, and current defaults.
- Reject unsupported `schema` values, malformed versions, unresolved references, duplicate YAML/Markdown role IDs, and unknown keys with explicit path-qualified `FleetError`s.
- Keep `parse_role_markdown` available for legacy definitions.
- Remove `prompt_append` from `_KNOWN_ROLE_KEYS` and `parse_role_markdown` in `blast/core/fleet.py`; rewrite the repo-local overlay test in `tests/test_fleet.py` to override the reviewer with a full prompt body instead.

**Verify:** focused parser/loader tests cover valid and invalid schema versions, relative prompt paths, role and fleet inheritance, prompt replacement versus inheritance (YAML and legacy Markdown), `prompt_append` rejected as an unknown key, overlays, duplicate definitions, and prompt edits invalidating the cache.

## Phase 2: Migrate the built-in coding fleet

**[DONE]**

- Move metadata and forms from `blast/fleets/coding/roles/*.md` frontmatter into `roles/*.yaml`.
- Leave prompt prose in Markdown files referenced by those YAML role definitions.
- Add `schema` to the built-in fleet and role definitions (no top-level `version`); keep existing `form.version` values unchanged.
- Update parity assertions in `tests/test_fleet.py` to verify every built-in role's resolved capabilities, form, and prompt.

**Verify:** the resolved built-in fleet has the same role names, director, capabilities, models, limits, forms, and prompt text as before.

## Phase 3: Pin resolved configuration per task

**[DONE]**

见 [任务快照、摘要与运行来源字段](fleet-config.md#mechanics)。

## Phase 4: Document and validate compatibility

**[DONE]**

- Document the YAML layout, schema version meaning, prompt hashing, task pinning, and legacy Markdown compatibility.
- Keep legacy Markdown roles loading with existing inheritance behavior; reject ambiguous same-layer YAML/Markdown definitions.
- Confirm package data includes fleet YAML, role YAML, prompt Markdown, and schema files.
- Run the targeted fleet/runtime tests, then the full test suite if targeted tests pass.

**Acceptance:** `tests/test_fleet.py`, role prompt tests, and `tests/test_runs.py` pass; invalid configuration fails before launch; legacy fleet fixtures still resolve; a task's resolved behavior is stable across configuration edits; new tasks use the updated configuration.
