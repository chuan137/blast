---
name: blast-project-setup
description: Set up a Blast project with a dedicated fleet, repository instructions for its planner, and a board-first workflow. Use for onboarding a project or moving work out of a native agent session.
---

## Project Discovery

* **Resolve the workspace** — Run the following in the intended repository. Check the registered ID and roots before configuring the project.

```bash
blast project show
blast project ls
```

* **Register a new project** — If the repository is unregistered, use its agreed project ID and root.

```bash
blast project init <PROJECT_ID> --root <ROOT>
```

* **Read existing policy** — Inspect the project's settings, each registered root's .blast overlay, and its maintained instructions (such as CLAUDE.md or AGENTS.md). Identify task-specific authority and manual operations.

## Fleet Setup

* **Extend the active fleet** — Create or merge the project root's .blast/fleet.yaml. Preserve existing roles, role instructions, model settings and the active base fleet. For a default project, start with this manifest.

```yaml
schema: fleet.blast/v1
name: <PROJECT_ID>
extends: coding
```

* **Brief the project planner** — Append project guidance in .blast/roles/planner/role.yaml (use the active director's role name for a custom director).

```yaml
schema: role.blast/v1
name: planner
extra_instructions: |
  Read and follow <ABSOLUTE_PROJECT_RULES_PATH> before planning each turn.
  Include applicable rules and source paths in worker briefs, including allowed operations and evidence required.
  Assign authorized work to board items. Ask the person for decisions and operations reserved for them.
```

* **Resolve placeholders** — Use the registered project ID and a path the headless planner can read from its worktree. Keep project instructions in their maintained file.
* **Verify loading** — Use the installed Blast runtime's load_project_fleet and director prompt builder to confirm the project name, inherited roles, and instruction path. Re-running setup should preserve equivalent configuration.
* **Handle existing tasks** — Inspect the pinned fleet. Carry the rules into an existing task through an authorized planner message or the person's next card answer. Keep its snapshot and pending decisions intact.

## Board Operation

* **Discuss evidence** — Open the relevant task, item, or diff in the dashboard and use Side for questions grounded in that view. Promote an answer only when the planner should act on it.
* **Request work** — Give the planner the outcome, scope, and acceptance evidence. Route questions requiring repository or environment inspection to an authorized board agent. Inspect its report on the item.
* **Handle decisions** — Answer an open human card on the card. Record manual execution results there and let the planner continue. Include the repository, worktree, and commit when they establish provenance.
* **Verify handoff** — Check the dashboard or task detail for a scheduled item, a report, or a specific waiting card. Report project setup and live execution separately.
