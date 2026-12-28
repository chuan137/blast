Vendored, unmodified builds (MIT, except highlight.js: BSD-3-Clause), so the dashboard works offline.

| file | package | version |
|---|---|---|
| preact.js | preact (dist/preact.mjs) | 10.29.8 |
| preact-hooks.js | preact/hooks | 10.29.8 |
| htm.js | htm | 3.1.1 |
| preact-signals.js | @preact/signals | 2.11.4 |
| signals-core.js | @preact/signals-core | 1.14.5 |
| highlight.min.js | highlight.js (classic script, BSD-3-Clause; cdnjs build) | 11.9.0 |

The bare imports inside these files are resolved by the import map in `dashboard.html`.
To upgrade: `npm pack <pkg>@<version>`, copy the `.mjs` file over, bump the table.
