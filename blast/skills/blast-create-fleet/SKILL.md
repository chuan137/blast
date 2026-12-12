---
name: blast-create-fleet
description: Analyze a repository's files and existing agent skills, then create and verify a project-specific Blast fleet for its workflows.
---

Start in the target checkout. Use `blast project show` and `blast project ls` to identify its registered roots and active project. Inventory tracked files plus relevant untracked instructions and skills. Read the manifests, CI jobs, test commands, repository instructions, existing .blast configuration, and applicable SKILL.md files under .agents/skills and .claude/skills. Resolve skill symlinks and inspect referenced scripts or assets before assigning them to a role.

Identify the work this project actually performs. Map each recurring workflow to a role, the source files that justify it, the skills it needs and a concrete verification command or artifact. Reuse an inherited role when its duties fit. Follow the repository's own division of responsibilities when choosing role names, prompts and permissions.

When creating or extending role forms, use structured fields primarily to drive the workflow. Before adding a field, identify who reads it, what decision or action it affects, and whether `summary` or optional `notes` already suffices. Omit fields with no distinct purpose. For example, a review verdict can stop the workflow. An explanation of a design choice belongs in `notes`.

Use report refs for existing PRs, commits and files. The harness records Git diffs automatically. In schema v2, declare delegation with `role:NAME` in options or defaults. Put prerequisites under input and review results under output. Describe what each field means and keep command syntax in CLI help.

Create the project fleet in the registered root's `.blast/`. For a new registration use `blast project init <id> --root <path>`. For an existing fleet merge the additions into its manifest and role files, preserving its base, director and customizations. For a fresh project start with:

```yaml
schema: fleet.blast/v1
name: <project-fleet-name>
extends: coding
```

Specialize inherited roles through `roles/<role>/role.yaml` with `schema: role.blast/v1`, the role's `name`, and `extra_instructions` grounded in repository paths. If adding a new role, supply its prompt via `prompt.path` and include it in the manifest's role selection. Follow the base fleet's role schema and specify only the capabilities the workflow needs. Put a role's skills under `roles/<role>/skills/<skill>/` beside its role.yaml. Preserve the complete skill directory, including relative references and scripts. Prefer a repository-relative symlink to its maintained source when it resolves in a fresh checkout. Use `roles/_shared/skills/` for skills used by all overlay roles with a role.yaml.

Verify with the Python environment that provides Blast. Load the registered project with `blast.core.fleet.load_project_fleet(Path(blast_home), project_id)`, using the actual Blast home and ID. Check the resolved fleet name, director, expected roles, prompts and each assigned SKILL.md in the role's skill_dirs. Resolve any loader errors and missing resources. Report the created paths, evidence behind the assignments and verification result. Creating the fleet completes the request without starting board work.
