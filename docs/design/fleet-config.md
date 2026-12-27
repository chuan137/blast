# Declarative Fleet Configuration

**[DONE]**

代码依据：[blast/core/fleet.py](../../blast/core/fleet.py) · [blast/policy/runtimes.yaml](../../blast/policy/runtimes.yaml) · [blast/agents/sandbox_matrix.py](../../blast/agents/sandbox_matrix.py) · [blast/fleets/coding/fleet.yaml](../../blast/fleets/coding/fleet.yaml)。

## Problem

Before YAML role definitions, the fleet manifest selected role names, while each role's capabilities, model limits, form, and prompt are split between YAML frontmatter and a Markdown body in `blast/fleets/<fleet>/roles/*.md`. The role parser and loader live in `blast/core/fleet.py`; task snapshots now pin the resolved roles and prompts.

Fleet configuration should make executable behavior explicit, schema-addressable, and inspectable as data while keeping fleet composition compact. Prompt prose remains Markdown, referenced from the role's YAML definition.

## Core Model

**[DONE]**

```text
fleet.yaml
  schema
  name + director
  role IDs ───────────────┐
                          v
roles/<role>/role.yaml  roles/<role>/prompt.md
  schema                  referenced Markdown
  capabilities            content hash (computed)
  models + limits
  form + form version
```

`schema` selects the document format as `<document>.blast/v<N>` (`fleet.blast/v1`, `role.blast/v1`): the document type leads, so it reads first when scanning files. Fleet and role documents carry no content version of their own: Git history and the task snapshot's digest identify a revision. `form.version` identifies the persisted form contract. The loader computes a hash of the fully resolved prompt text to identify the exact instructions; it is not a manually maintained version.

When designing a fleet, [use structured fields primarily to drive workflow decisions](work-item-forms.md#表单设计原则).
For each proposed field, identify who reads it and what they do with it. If an explanation
fits in `summary` or optional `notes`, keep it there.

Set `form.schema_version: 2` in a role definition to use the current field syntax. Group
definitions under `fields.input` and `fields.output`; the group determines the field's role,
so individual field definitions do not need `fill`. Set `schema_version: 2` on a fleet
manifest to group shared fields the same way. Older list-shaped definitions and task
snapshots retain their existing semantics.

- `label` names a field in the UI. `description` explains when and how agents use it.
- `input` fields are supplied before a worker runs; `output` fields are reported by the worker.
- Human-facing forms use the `input` group.
- `default` supplies the value when the creator omits the field. A prefilled item
  carries its own value. Choice and role options accept `{value, description}` entries.
- `type: [ref]` accepts an array of references. Set `kind: file` to specify file references.
- A role field accepts a role name from its options or JSON null to disable delegation.
  In schema v2, omit `type` and use `role:NAME` in the default or options. Use this
  prefix consistently across all options and any non-null default. An input delegate
  runs before implementation. An output delegate normally runs after the report.
  Explicit `type: role` declarations with plain role names remain valid.

```yaml
fields:
  input:
    - name: tdd
      options: [role:tester]
      on_halt: stop
  output:
    - name: review
      default: role:reviewer
      when: has_diff
```

This example applies to custom fleets and older snapshots. The bundled coding fleet schedules a `tester` step in the [flow](declarative-flows.md#测试先行). Keep field descriptions focused on what the delegate provides.
Use report refs for delivery links such as `pr:128` and `commit:abc1234`.
The harness records diffs automatically.

The fleet remains an index of active roles:

```yaml
schema: fleet.blast/v1
name: coding
director: planner
roles:
  include: [planner, explorer, implementer, reviewer]
```

Each included ID resolves to `roles/<id>/role.yaml` (the older flat `roles/<id>.yaml` still loads; both for one role is an error). A role directory is self-contained: `role.yaml`, `prompt.md` and `skills/<name>/SKILL.md`; other directories under `roles/` (e.g. `_shared`) are not roles. A role document owns its behavior and references its prompt:

```yaml
schema: role.blast/v1
name: reviewer
kind: worker
profile: reviewer
models: [haiku, sonnet, opus]
prompt:
  path: prompt.md
form:
  version: 1
  fields:
    output:
      - name: verdict
        type: choice
        options: [pass, fail]
        required: true
        halt_on: [fail]
```

Isolation is its own field: `isolation: srt` on a role, project or item (`none` is the default). It is never chosen by model name, and a project cannot lower a role's `srt` to `none`. Outside the Reviewer, only a project role file (for example `.blast/roles/explorer/role.yaml`) may declare `isolation: srt` on an existing role; user-level or derived fleet layers cannot (`parse_role_markdown` with `project_override` in `blast/core/fleet.py`). Under SRT the Explorer's board permission is narrowed to `context`, `diff`, `refs`, `ref`, `report` and `ask`; `yield`, `show`, `ls` and `ask --todos/--output-fields` are not served, and an ask resumes the item in a new session.

Capability and switch are separate layers:

- **Capability**: what SRT can run. [runtimes.yaml](../../blast/policy/runtimes.yaml) declares it per runtime. It is package data that projects and fleets cannot override (see [agent-runtime.md](agent-runtime.md#role-permissions-across-runtimes)).
- **Switch**: whether a run is isolated. `isolation: srt` sets it. Declaring it adds no capability.

The configuration layer checks the two against each other in two places:

1. **Fleet load**: a role that declares `isolation: srt` must list at least one model whose runtime can run it, or the load fails with a `FleetError`. A list that also holds unsupported models loads. A task's stored fleet snapshot is restored without this check.
2. **Project model settings**: for such a role, saving a model that cannot run it is refused.

A default model that nobody selected explicitly can still be unsupported. The launch check covers it: the run is refused before spawn and never falls back to an unsandboxed run.

The role x model result is visible, read-only, through `blast set --project --show-sandbox` (`--json` for data) and the **Sandbox** section of the Settings page. Both read the same source as `GET /api/projects/sandbox?project=ID`. "Unsupported" means SRT cannot run the combination, whether or not the role declares isolation. It is a capability view: launch requirements such as macOS or a full Claude model ID are not judged there. Change isolation in the CLI settings or YAML. Each cell also says whether the run produces memory input. While every LTM input is off, that is proxy or native capture of a run that is not isolated. Once any input is on, the LTM reads session transcripts only, so a cell produces only if the role's input is on for this project, capture is not off and the runtime is claude or codex, isolated or not. The CLI text also prints the project's lead and explorer switches.

Removed keys fail at load with a `FleetError` that names the equivalent:

| Removed | Write instead |
| --- | --- |
| `capabilities`, `writes` | `profile: <name>` (`workspace: ro` or `rw`) |
| `tools`, `allowed` | the profile's `board_ops` for `blast bb ...`; `shell: true` for a general shell |
| a narrow rule (`Bash(git log *)`, `Read(src/**)`) | no equivalent field; refused, never turned into `shell: true` |
| model `codex-srt:<model>` | the plain model plus `isolation: srt` |

A role can append a multiline `extra_instructions` string to its resolved prompt. Omit `prompt.path` on an overlay to extend the inherited prompt. An explicit prompt body replaces the inherited text before the local instructions are appended. Task snapshots pin the resulting prompt.

### Sandbox grants

A profile may add two optional fields to the five it already has (`workspace`, `scratch`, `shell`, `network`, `board_ops`):

- `reads: [<class>, ...]` names classes of extra read-only paths.
- `network` accepts the class `kube` beside `model` and `board`.

Profiles live in the project's `.blast/profiles/*.yaml`, which agents can edit, so they hold classes only. The concrete resources live in `$BLAST_HOME/projects/<id>/project.json`, which agents can neither read nor write. `blast set` writes the `sandbox` section:

```json
"sandbox": {
  "reads": {"upstream": ["~/ccloud/repos/manila"]},
  "kube": {
    "contexts": {"qa-de-1": "sci-agent/sci-agent"},
    "kubectl": "~/Library/Caches/SAPCC/u8s/kubectl-v1.35.8"
  }
}
```

- `reads` maps each class to a list of directories.
- `kube.contexts` maps a kube context to `<namespace>/<service-account>`. `kube.kubectl` is the pinned `kubectl` binary the sandbox may run.

A grant takes effect only when both sides declare it. If a profile lists a class the project does not declare, the run fails to start and the error says what is missing (for example, `profile 'explorer' reads class 'upstream' but project has no sandbox.reads.upstream`). If the project declares a class that no profile in the fleet lists, that is a config error naming the class. A role without `reads` starts as before and gets no extra paths. `sandbox.kube` follows the same rule: a profile with `network: [model, board, kube]` and no project `sandbox.kube` (contexts and `kubectl`) fails the start and names what is missing; a project `sandbox.kube` that no profile in the fleet lists is a config error; a role whose profile lacks `kube` starts as before. A grant is never loosened or ignored silently. A role's inline `sandbox` can only narrow what its profile grants. Roles and projects without these fields behave as before. Skills need no switch: the role's `skills/` directory loads under SRT too. See [SRT grants](agent-runtime.md#srt-grants) for enforcement and [srt-grants-plan.md](srt-grants-plan.md) for the delivery steps.

There is one active source definition per fleet and role. Older source revisions remain in Git history; parallel version directories are not required. A task pins the fully resolved fleet and referenced prompt contents when it first starts. Later runs on that task use the pinned snapshot; new tasks use the current project configuration. A task without a snapshot (including a pre-existing task) is pinned on its first agent run.

## Mechanics

**[DONE]**

- Validate each YAML document against the schema named by its `schema` field and reject unknown keys, unsupported schema versions, invalid references, and invalid field values with the source path in the error.
- Resolve included role IDs, role inheritance, fleet inheritance, and project overlays into one `FleetDef`. Cache fingerprints include all referenced fleet, role, and prompt files.
- Resolve a role's prompt against its base role: an omitted `prompt` (or an empty legacy Markdown body) inherits the base's effective text; `prompt.path` (or a non-empty legacy body) replaces it completely. Prompt composition is not supported. A role with `replace: true` has no base prompt to inherit. The snapshot stores the final effective text and its hash.
- Keep form versioning independent of prompt identity. Compute the prompt hash from the final resolved text and retain that text in the task snapshot so the snapshot is replayable, not merely identifiable.
- Store the task snapshot and its digest as task-owned configuration provenance. Record the digest, the role's prompt hash, and form version on every `AGENT_STARTED` event.
- Preserve the existing role-Markdown reader as a compatibility path. If both a YAML role and a legacy Markdown role define the same ID in one layer, reject the ambiguity rather than silently choosing one.
- Continue exposing the resolved role form through existing `FleetDef.to_dict()` consumers. No dashboard-specific or duplicate form representation is introduced.

## Scenarios

**[DONE]**

1. A new task snapshots the project's resolved fleet. Updating a role or prompt afterward does not change that task's subsequent runs; a newly created task receives the updated definition.
2. A legacy task with no snapshot is resolved and pinned before its first agent run. Human-only tasks need no snapshot until an agent run is requested.
3. A custom role inherits a base role, overrides its YAML fields, and references a prompt. The resolved snapshot includes the effective values and exact prompt content.
4. An invalid schema version, missing prompt, duplicate legacy/YAML role, or invalid form fails before an agent process is launched.

Compatibility checks in [fleet tests](../../tests/test_fleet.py) and [role directory tests](../../tests/test_role_dirs.py) cover legacy Markdown inheritance, same-layer name collisions, cache invalidation after a prompt edit, and replay of a pinned snapshot. When changing the loader or package layout, also check that the packaged schemas, role YAML and prompt files resolve to the expected capabilities, limits, models and forms before launching an agent.

## Simplifications

**[DONE]**

- Remove role configuration from Markdown frontmatter after built-in roles are migrated; Markdown files contain prompt prose only.
- Remove `prompt_append` from role metadata without a compatibility path: no built-in or known user role uses it, and a legacy role that still sets it fails with an unknown-key error.
- Do not add a second runtime role/form schema or require users to keep parallel role versions in the repository.
- Do not change work-item form storage or form version semantics as part of this migration.
