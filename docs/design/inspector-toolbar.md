# Inspector toolbar: one quiet header for Timeline, Files, Changes

**[DONE]**

代码依据：[blast/static/app/changes.js](../../blast/static/app/changes.js) · [blast/static/dashboard.html](../../blast/static/dashboard.html)。

Status: implemented (t39; designed in t38). Supersedes the toolbar/jump-strip details in [step-outputs-and-diff.md](step-outputs-and-diff.md).

## Problem

- **Before the shared toolbar.** Files uses `#inspector-bar` with `#file-tabs` squeezed beside Timeline | Files | Changes; Changes leaves that row empty and builds its own toolbar below.
- **Crowded diff toolbar.** `.dv-bar-r1` + `.dv-bar-r2` + `.dv-jump` = 3 rows, 75-110px plus a 30px strip, ~11 bordered boxes, 3 font sizes, 3 border styles (`.dv-btn`, `.dv-pill`, `.dv-pick`).
- **Fragile state.** A wrong tab check (dashboard.html ~l.2197), an `opacity:0` hack (~l.1144) and a divider rule (~l.1052) hide chrome per tab.
- Goal: Files and Changes look like the same UI, with no loss of fast step/file navigation and no horizontal overflow (Wrap default ON).

## Core 2-tier model

**[DONE]**

| Tier | Element | Height | Content |
|---|---|---|---|
| 1 | `#inspector-bar` | 52px | Identical in every tab: `.rt-tabs` (Timeline, Files, Changes) left; panel icons right (Wide, window/close) as `.icon-btn`. No mode-specific controls. |
| 2 | `#inspector-sub` (new) | 40px | One row, `flex-wrap: nowrap`, `min-width: 0`, hairline below, 12px type, borderless `.icon-btn` grammar. Content depends on the tab. |

- **Timeline**: Tier 2 hidden (N=0 clean, no empty bar).
- **Files**: existing `#file-tabs` (moved into the Tier 2 host), file picker, copy, all `.icon-btn`. `#inspector-meta-row` stays a single `.pane-sub` line.
- **Changes**: the diff nav row (below).
- **State model**: exactly one of `body.rt-on-timeline | rt-on-files | rt-on-changes`; all show/hide is class-driven CSS. No per-element JS visibility, no opacity hacks.
- Why not put the nav beside the tabs (option B): at 420px it clips the tabs, the very bug `#file-tabs` causes today. Tier 1 stays identical so switching tabs never shifts layout.

## Exact controls and placement (Changes)

**[DONE]**

| Control | Placement | Notes |
|---|---|---|
| Source picker (native select, `.project-pick`) | Tier 2, always | `flex:1`, ellipsis, `min-width:110px`; lists task total then steps |
| Step prev / next | Tier 2 `.icon-btn`, never hidden | keys `,` `.`; title names target and key |
| All changes | Tier 2 text ghost button, only when a step is selected | becomes an icon below 480px |
| File prev / next | Tier 2 `.icon-btn`, never hidden (disabled at the ends) | keys `k` (prev) `j` (next); only with 2+ files |
| n/N counter | 12px `tabular-nums` button | opens file-jump popover |
| Stat `N files +A -D` | inline muted, only at panel width >= 720px | else in popover header and counter tooltip |
| More `⋯` | `.menu` | Wrap (default ON, `.check`), Collapse/Expand all, branch/where as `.menu-label` header |
| Shared-worktree warning | amber dot on `⋯` + first menu line, only when true | if the dot proves too subtle, add a one-line amber `.pane-sub` while shared |
| Wide | Tier 1 panel icon | changes panel width for every tab |

Order in the row: `[picker ……] [‹][›] [All changes] [↑][n/N][↓] [stat] [⋯]`.

### Navigation budget (acceptance)

**[DONE]**

| Action | Cost |
|---|---|
| Next/prev step, back to All changes, next/prev file | 1 click or 1 key |
| Jump to any step | 2 actions (picker) |
| Jump to any file | 2 actions (n/N popover) |
| Toggle Wrap / Collapse all / Wide | 2 actions (⋯), Wide 1 |

## Wireframes

**[DONE]**

Timeline (no Tier 2):

```
420px                                   750px
┌──────────────────────────────────┐   ┌────────────────────────────────────────────────────────────┐
│ Timeline Files Changes   [▭] [✕] │   │ Timeline Files Changes                          [▭] [✕]    │
├──────────────────────────────────┤   ├────────────────────────────────────────────────────────────┤
│ (timeline content)               │   │ (timeline content)                                         │
```

Files:

```
420px                                   750px
┌──────────────────────────────────┐   ┌────────────────────────────────────────────────────────────┐
│ Timeline Files Changes   [▭] [✕] │   │ Timeline Files Changes                          [▭] [✕]    │
├──────────────────────────────────┤   ├────────────────────────────────────────────────────────────┤
│ a.py  b.js  c.md  [⌄]      [⧉]   │   │ a.py  b.js  c.md  d.css  [⌄]                         [⧉]   │
├──────────────────────────────────┤   ├────────────────────────────────────────────────────────────┤
│ path/to/a.py · meta (.pane-sub)  │   │ path/to/a.py · meta (.pane-sub)                            │
```

Changes:

```
420px                                   750px
┌──────────────────────────────────┐   ┌────────────────────────────────────────────────────────────┐
│ Timeline Files Changes   [▭] [✕] │   │ Timeline Files Changes                          [▭] [✕]    │
├──────────────────────────────────┤   ├────────────────────────────────────────────────────────────┤
│ [Implement ▾…] ‹ › ⟲ ↑ 1/3 ↓  ⋯ │   │ [Implement ▾………] ‹ › All changes ↑ 1/3 ↓ 3 files +42 −7  ⋯ │
├──────────────────────────────────┤   ├────────────────────────────────────────────────────────────┤
│ ▾ blast/agents/gitsnap.py +30 −5 │   │ ▾ blast/agents/gitsnap.py                +30 −5   ↑ ↓      │
```

(`⟲` = All changes as an icon below 480px.)

## Popover and menu behaviour

**[DONE]**

- **File-jump popover**: `.menu-wrap > .menu` of `.menu-item` rows: basename bold, dir faint (middle/start ellipsis), `+/-` right, `.check` on the active file, `max-height: 320px`, scrolls. Opens from n/N; header carries the stat. On open it scrolls the active row into view (`block: nearest`).
- **Anchoring**: to the Tier 2 row (`.menu-wrap.sub-pop` is `position: static`, the row is `position: relative`), `right: 8px`, `max-width: calc(100% - 16px)`; rows `min-width: 0` with ellipsis so they never scroll sideways. It must not live inside an overflow-clipped row (Tier 2 has `overflow: visible`; only the picker clips).
- **Close**: on pick, a press outside `.sub-pop`, or Esc (state lives in `Diff`, so the page's Esc reaches it through `changesKey`). Picking calls the unchanged `jumpTo()`.
- **⋯ menu**: same `.menu` primitives; Wrap and Collapse/Expand are `.menu-item`s (Wrap with `.check`); closes after a pick like every menu item.
- **Keyboard** (page keydown handler → `blastUI.changesKey`): `,` `.` previous / next step, `k` `j` previous / next file, Esc closes an open diff popover first (before it would close the item thread). Only when Changes is active and focus is not in an input/select/textarea/contenteditable, and never with Ctrl/Cmd/Alt. `[` `]` stay the sidebar / panel toggles (and `P` `T` `1` `2` `3` keep theirs). Hints shown in titles and as `.kbd` in the popover header and `⋯` menu. Reuses `pick()` and `jumpTo()` unchanged.

## N=0 and narrow-width rules

**[DONE]**

| Case | Rule |
|---|---|
| Timeline tab | Tier 2 hidden |
| Task total selected | no All changes button |
| 0 or 1 file | file prev/next and n/N hidden; stat still follows the width rule |
| No steps with diff | step arrows hidden; picker shows only the task total |
| No changes at all | Changes shows the existing empty state; Tier 2 hidden |
| < 720px panel | stat moves into popover header + counter tooltip |
| < 480px | All changes becomes an icon; picker ellipsizes (min 110px); arrows never hide |
| Any width, Wrap ON | `scrollWidth <= clientWidth` for panel, Tier 2, popover and every `.dv-*` block |
| Short windows | vertical cost is 52 + 40px; if too tall, revisit folding Tier 2 into Tier 1 (craft dissent), not hiding nav |

## Explicit deletions

**[DONE]**

- **CSS** (dashboard.html ~l.1066-1100): `.dv-bar`, `.dv-bar-r1`, `.dv-bar-r2`, `.dv-btn` (all states), `.dv-pill`, `.dv-pick`, `.dv-all`, `.dv-nav*`, `.dv-sum`, `.dv-shared` box, `.dv-jump`, `.dv-jump-t`, `.dv-jump-hint`, `.dv-jump-f`; the `opacity:0` hack (~l.1144); the divider rule (~l.1052) becomes class-driven.
- **JS**: bar markup in `Diff()` (changes.js ~l.311-323) replaced by one `DvSub` row; inline jump list (changes.js ~l.210-217) replaced by the popover; the wrong tab check (~l.2197) replaced by the three-state body class.
- **Concepts**: the third (jump) row, the fold/unfold jump strip, the bordered `dv` button dialect, Wrap/Collapse/Wide as permanent buttons.
- **Kept**: `.dv.is-wrap` rules (~l.1120-1135), Wrap default ON, sticky file headers with their `↑ ↓`, auto-widen on entering Changes.
- **Acceptance**: grep for the deleted `dv-bar|dv-btn|dv-pill|dv-pick|dv-jump|dv-nav|dv-all|dv-sum` selectors returns 0.

## Implementation notes (t39)

**[DONE]**

- **Ownership**: `Diff` (app/changes.js) draws its row, `DvSub`, into `#inspector-sub-changes` through a small `Portal` (a separate Preact root rendered in a layout effect; cleared when `Diff` unmounts). Nothing else draws into that slot; `#inspector-sub-files` keeps the page-owned `#file-tabs`, picker and copy. Both slots are `display: contents`, so their children are the row's flex items.
- **N=0**: `DvSub` returns nothing when there are neither files nor steps; `body.rt-on-changes #inspector-sub:has(> #inspector-sub-changes:empty)` then hides Tier 2. With steps but no task-level files (a non-worktree task), the picker and step arrows stay so a step can be reached.
- **Widths**: `#right-inspector` is the `panel` size container; `@container panel (min-width: 720px)` shows the stat, `(max-width: 479px)` turns All changes into its icon.
- **Turn-based tasks**: no tabs and no `rt-on-*` class, so Tier 2 shows the Files chrome; Tier 1 holds Wide and the window controls.

## Acceptance checks

**[DONE]**

- At panel widths of 420 px and 750 px, check Timeline, Files and Changes in both themes. The common header stays aligned. On Changes, open the file picker with wrapping enabled and a long path selected. The picker, panel and diff rows must fit horizontally.
- Switch tabs and focus an input before trying the step and file shortcuts. They should navigate only when Changes is active and the focus is outside an input. Esc and an outside click dismiss the picker.
- Exercise zero steps, one file, and a non-worktree task with step diffs but no task-wide files. Only available navigation should appear, and a recorded step diff must remain reachable.

Component checks live in [the dashboard DOM tests](../../tests/integration/js/components.mjs).
