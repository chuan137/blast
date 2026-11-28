---
name: prompt-spec-writer
description: Write, refactor, and audit LLM system prompts, agent instructions (PROTOCOL.md, ROLE.md and etc.), CLAUDE.md rules, and SKILL.md files into token-efficient, Markdown-sectioned rulebooks (XML only at injection). Use when authoring, compressing, or reviewing agent prompts. Do NOT use for human-facing Markdown docs (READMEs, ADRs, design specs).
---

## Scope and Modes

* **Targets**: System prompts, role prompts (`PROTOCOL.md, ROLE.md`), `CLAUDE.md`, and `SKILL.md` files. **MUST NOT** apply this structure to human-facing documentation.
* **Modes**: Execute **Write** (new prompt), **Refactor** (compress existing prompt), or **Audit** (report defects without rewriting) based on user intent.

## Structural Standards

* **YAML frontmatter**: Place `---` frontmatter at the top of `SKILL.md` files, above all headings.
* **Markdown section headings**: Title each functional module with a `## Title Case` heading (e.g., `## Environment and Rules`, `## Workflow`, `## Failure Handling`, `## Output Contract`). **NEVER** write XML section tags inside prompt files.
* **XML only at injection**: Let code wrap each prompt file in an outer `<snake_case>` tag when injecting it (`xml_section()` in `blast/prompting.py`, `roles.py`, `stages.py`, plus `step_task.md` / `plan_task.md`). **NEVER** nest injected XML deeper than the wrapper.
* **Flat hierarchy**: Keep headings at `##` (**max 2 levels**, `###` only for sub-modules).
* **Execution order**: Sequence top-level headings chronologically: Scope/Permissions → Read/Context → Workflow → Failure Handling → Output/Stop.
* **Markdown internals**: Write all rules inside each section as bold-lead bullets (`* **Rule Name**: Imperative rule`) with max 1 level of sub-bullets. **NEVER** put narrative intros above bullets.
* **Code isolation**: Place all CLI commands, JSON schemas, and templates in fenced code blocks (` ```bash `, ` ```json `). **NEVER** inline multi-flag commands in prose.

## Writing Rules

* **Imperatives only**: Strip intros, transitions, and motivational filler. Begin every rule with an imperative verb (*Run*, *Set*, *Use*, *Return*).
* **Hard bans**: Mark forbidden actions with uppercase **NEVER** or **MUST NOT**. **NEVER** use soft hedges (*"try not to"*, *"avoid"*, *"ideally"*, *"typically"*).
* **Concrete bounds**: Quantify all limits and enums (`max 120 chars`, `a-z0-9_-`, `exit code 3`). Target `≤ 1,500 tokens` for `ROLE.md` and `≤ 1,000 tokens` for `SKILL.md`.
* **Bullet budget**: Keep each bullet to 1–2 sentences (`≤ 30 words`). Split multi-part rules into sub-bullets.
* **Delimiters**:
  * Use `—` between command/term and description, and `/` between mutually exclusive options (`pass / fail`).
  * Use `<UPPER_CASE>` inside backticks or code fences only for placeholders (`<TASK_ID>`). **NEVER** write unfenced `<snake_case>` placeholders in prose.
* **Single source of truth**: State each rule once in its primary section; deduplicate repeated instructions across the file.

## Failure and Edge Cases

* **Rule preservation (Refactor)**: Retain 100% of operational rules, CLI flags, schemas, exit codes, and stop hooks from the source prompt.
* **Source contradictions (Refactor)**: **NEVER** silently drop a conflicting rule. Flag the conflict in a `Conflicts` note after the prompt and ask the user to resolve it.
* **Missing bounds (Refactor)**: **NEVER** invent arbitrary limits for vague source rules; preserve the original constraint and flag it for quantification.
* **Fallback coverage**: Ensure every authored prompt defines explicit handling for errors, invalid inputs, blocked states, and stop conditions.

## Output Contract

* **Chat delivery (Write / Refactor)**: Output the complete file inside a single 4-backtick fence (` ````markdown `) so nested triple-backtick blocks render intact, with zero surrounding chatter.
* **File edit delivery (Write / Refactor)**: When editing a file on disk directly, write raw file content and reply with one line stating the file path and token delta.
* **Audit delivery**: Output only a defect table (`| Section | Issue Type | Current Text | Proposed Fix |`) without rewriting the file.
  * Allowed `Issue Type` values: `Bloat` / `Missing Ban` / `Broken Structure` / `Vague` / `Duplicate` / `Contradiction`.
