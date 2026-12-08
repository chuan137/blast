# Inspector toolbar: implementation plan

**[DONE]**

代码依据：[blast/static/app/changes.js](../../blast/static/app/changes.js) · [blast/static/dashboard.html](../../blast/static/dashboard.html)。

Design: [inspector-toolbar.md](inspector-toolbar.md). The selectors below identify the implementation and its acceptance cases.

## Files

**[DONE]**

| File | Change |
|---|---|
| `blast/static/dashboard.html` | Add `#inspector-sub` host (40px, nowrap, hairline) under `#inspector-bar`; move `#file-tabs` and Files controls into it; three-state `body.rt-on-*` class; delete dv toolbar CSS and hacks; add `.sub-*` rules; Wide icon into Tier 1 |
| `blast/static/app/changes.js` | Replace bar markup (~l.311-323) with `DvSub`; replace inline jump list (~l.210-217) with popover; add `⋯` menu; counter becomes popover trigger |
| `blast/static/app/*` keydown (~l.3363 in dashboard.html) | Add `,` `.` `j` `k` Esc, Changes-only, ignore inputs (`[` `]` stay sidebar/panel) |
| `tests/integration/js/components.mjs` | DOM tests below |
| `tests/` Playwright/visual script | Overflow and visual checks below |

## Steps (each leaves the app working)

**[DONE]**

1. **State model**: set exactly one of `rt-on-timeline|files|changes` on tab switch (replace check ~l.2197). Drive Tier 2 visibility from it; delete the `opacity:0` hack and divider rule.
2. **Tier 2 host**: create `#inspector-sub`; move `#file-tabs`, picker, copy in; remove them from `#inspector-bar`. Move Wide to Tier 1 `.icon-btn`.
3. **DvSub** in `changes.js`: picker (`.project-pick`), step ‹ ›, All changes ghost button, file ↑ n/N ↓, stat (>=720px via container class), `⋯` `.menu` (Wrap `.check`, Collapse/Expand all, branch label, shared line + amber dot).
4. **File-jump popover** `.menu-wrap > .menu`: rows with basename/dir/±/`.check`, `max-height:320px`, active row `scrollIntoView({block:'nearest'})`; reuse `jumpTo()`; close via existing `.menu` handler.
5. **Keyboard**: extend the keydown handler (`,` `.` steps, `j` `k` files, Esc); reuse `pick()` and `jumpTo()`; `.kbd` hints in titles.
6. **Delete** old CSS/JS (list in the design doc), then grep.
7. Update `step-outputs-and-diff*.md` if implementation deviates.

## CSS to unify / delete

**[DONE]**

- **Reuse, no new button class**: `.icon-btn`, `.project-pick`, `.menu`, `.menu-wrap`, `.menu-item`, `.menu-label`, `.check`, `.pane-sub`, `.kbd`.
- **New**: `#inspector-sub` (+ `.sub-grow`, `.sub-stat`, `.sub-count`), one height, 12px type.
- **Delete**: `.dv-bar`, `.dv-bar-r1`, `.dv-bar-r2`, `.dv-btn*`, `.dv-pill`, `.dv-pick`, `.dv-all`, `.dv-nav*`, `.dv-sum`, `.dv-shared`, `.dv-jump`, `.dv-jump-t`, `.dv-jump-hint`, `.dv-jump-f`, opacity hack.
- **Keep**: `.dv.is-wrap` rules, `.dv-hunk`, `.dv-lines`, `.dv-scroll`, `.dv-row`, `.dv-code`, sticky file header.

## JS/DOM tests (`components.mjs`)

**[DONE]**

- Tab switch sets exactly one `rt-on-*` class; Timeline hides `#inspector-sub`.
- Files mode: `#file-tabs` is a child of `#inspector-sub`, not `#inspector-bar`.
- Changes with step selected: All changes present; task total: absent.
- 1 file: no file arrows or n/N; 0 steps: no step arrows.
- n/N click opens popover with N rows, active row `.check`; pick calls `jumpTo`, closes; Esc and outside click close.
- Keys `, . j k` move step/file in Changes; no-ops in other tabs and inside inputs; `[ ]` untouched.
- Wrap defaults ON; toggling lives in `⋯`; `expand.get('diff-wrap')` semantics unchanged.
- Shared worktree: amber dot and menu line only when `shared`.
- `grep -rE "dv-(bar|btn|pill|pick|jump|nav|all|sum)" blast/static` returns 0.

## Visual checks (Playwright, light and dark)

**[DONE]**

- Panel 420px and 750px for Timeline, Files, Changes: Tier 1 identical, Tier 2 40px, no borders on controls, screenshots compared with wireframes.
- `scrollWidth <= clientWidth` on panel, Tier 2, `.dv-scroll`, `.dv-lines`, `.dv-hunk`, `.dv-row`, with Wrap on, and with the jump popover open at 420px.
- Long names/paths: picker and popover rows ellipsize; popover not clipped; stat appears only at >= 720px; All changes becomes icon < 480px.
- Changes chrome measures 52 + 40px.
- Risks to confirm: amber dot sufficiency; short-window vertical cost.
