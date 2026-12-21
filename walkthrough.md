# t202 Verification Walkthrough — Lead decision highlight on the main timeline

**Feature under test:** An explicit decision message renders as a persistent, amber/green-highlighted beacon card that stays IN PLACE on the main timeline (never folded into `之前的对话` / `.topic-history`), with `data-decision="1"`, a `[决策]` badge, and an expanded body. Plain messages keep the 64-char preview + fold-when-settled behavior. Time order stays strictly monotonic.

**Verdict: PASS** for the dual-surface contract (CLI `[决策]` marker + all four DOM assertions a–d).

---

## Environment

- Ran everything from the worktree `/Users/D067954/Claude/blast/.worktrees/t202` (branch `blast/t202`).
- The verify-blast skill lives only in the MAIN checkout, and `bin/sandbox` / `bin/run-cli` resolve `BLAST_SRC` relative to the script's own location (`.../bin/../../../..`). To make the sandbox serve the WORKTREE's code (where the `--decision` flag and `data-decision` DOM live), I copied the skill's `bin/` into the worktree at the same relative path so `BLAST_SRC` resolves to `/Users/D067954/Claude/blast/.worktrees/t202`.
- Isolated sandbox: `BLAST_VERIFY_DIR=/tmp/blast-verify-t202`, port `18765`, flags `--no-agents --no-next-guess --no-embed`. Zero touch to `~/.blast` or the production `:8765` server (left running, untouched).
- IMPORTANT gotcha: my shell inherited `BLAST_HOME=/Users/D067954/.blast` and `BLAST_PROJECT=blast`. `run-cli` uses `${BLAST_HOME:-...}`, so the first `bb` calls hit PRODUCTION. I `unset BLAST_HOME BLAST_PROJECT` for every subsequent `run-cli` call. (The sandbox *server* was always correctly isolated — it passes `--home` explicitly.)
- Confirmed the server serves the worktree's static JS: `curl .../static/app/topic.js | grep data-decision` → 1 hit (absent on main).

## Exact CLI commands

```bash
cd /Users/D067954/Claude/blast/.worktrees/t202
# make BLAST_SRC resolve to the worktree
cp <main>/.agents/skills/verify-blast/bin/{sandbox,run-cli} .agents/skills/verify-blast/bin/

export BLAST_VERIFY_DIR=/tmp/blast-verify-t202
.agents/skills/verify-blast/bin/sandbox reset
.agents/skills/verify-blast/bin/sandbox start

RC=".agents/skills/verify-blast/bin/run-cli"   # always with: unset BLAST_HOME BLAST_PROJECT

$RC bb declare "缓存策略讨论" --goal "决定 add() 的缓存方案"            # -> t1
# PLAIN message A
$RC bb msg t1 "先看看现有的缓存实现…这是一条普通的背景消息，不是决策。"
# DECISION message D (multi-point) via --decision  (flag accepted on worktree code)
$RC bb msg t1 "决策（来自用户）：采用 LRU 缓存并推迟 TTL。" --decision \
   --point "选 LRU 缓存实现 add() 的结果缓存" \
   --point "推迟 TTL 过期策略到下一个迭代" \
   --point "缓存容量上限设为 1024 条"
# PLAIN message B
$RC bb msg t1 "好的，按上面的决策推进。这也是一条普通消息。"
# downstream work item W, driven to DONE without an LLM agent via claim + report
$RC bb add t1 "实现 LRU 缓存" --role implementer --key impl-lru --goal "按决策实现 add() 的 LRU 缓存"
$RC bb claim t1/impl-lru --json          # -> item running; yields BLAST_RUN_ID + BLAST_CLAIM_TOKEN
BLAST_RUN_ID=… BLAST_CLAIM_TOKEN=… BLAST_ITEM=impl-lru BLAST_TASK=t1 BLAST_PROJECT=demo \
  $RC bb report t1 --item impl-lru --summary "LRU cache implemented" \
    --point "add() results cached via LRU, cap 1024" --point "TTL deferred per decision" \
    --field tests="all green" --field output_lang="en"     # -> item done

# To exercise the fold path for A and B (no planner agent runs under --no-agents, so plain
# turns never reach a settled state on their own), settle them with bb drop:
$RC bb drop t1/planner@1 --summary "fold A: settle the plain message for the timeline test"
$RC bb drop t1/planner@3 --summary "fold B: settle the plain message for the timeline test"
```

**`--decision` flag was ACCEPTED** by the worktree `run-cli` (no legacy-prefix fallback needed). The decision text also happens to begin with `决策（来自用户）：`, so the legacy-prefix path is covered incidentally.

## CLI surface: `bb show t1`

```
items (approve none): spent $0.00 of $5.00
  planner      ready    [planner@1] 先看看现有的缓存实现…这是一条普通的背景消息，不是决策。
  planner      waiting  [planner@2] [决策] 决策（来自用户）：采用 LRU 缓存并推迟 TTL。  (queued)
  planner      waiting  [planner@3] 好的，按上面的决策推进。这也是一条普通消息。  (queued)
  implementer  done     [impl-lru] 实现 LRU 缓存
                        [t1.5] LRU cache implemented
```

The `[决策]` marker appears ONLY on the decision line (`planner@2`), NOT on the plain messages (`planner@1`, `planner@3`). Driven by `(it.get("why") or {}).get("decision")` in `blast/cli/comm.py`. **CLI: PASS.**
(After the two `bb drop`s, `planner@1`/`planner@3` show state `dropped`; `planner@2` keeps `why.decision=True`.)

## Web surface: rendered Preact DOM

Rendered the live Preact + SSE app with headless Google Chrome driven over the DevTools Protocol (no puppeteer available; `--dump-dom` hangs because the SSE EventSource keeps `load` pending, so I used CDP `Page.navigate` + polled `Runtime.evaluate` on `document.documentElement.outerHTML` until `activity-entry` appeared). Extracted `/tmp/t202-dom2.html` (~397 KB). All four assertions checked against the main `<div class="stream">` container only.

- **(a) Decision card — PASS.** `<article class="msg is-activity is-decision …" data-eid="activity:t1.2" data-decision="1">` with `<span class="msg-badge is-decision">[决策]</span>` and an expanded `<div class="msg-text is-full">` containing all three numbered points (`<ul><li>…LRU…</li><li>…TTL…</li><li>…1024…</li></ul>`). It is NOT a 64-char preview (no `msg-title`-only rendering).
- **(b) A and B folded — PASS.** Both plain messages render inside `<details class="topic-history">` folds (summary `之前的对话`), as lightweight previews (`msg-title`, no `msg-text is-full`, no `data-decision`).
- **(c) Separate folds, decision between — PASS.** Exactly TWO `<details class="topic-history">` elements in the stream: A in fold #1, B in fold #2, and the decision card renders in place (fold = NONE) between them.
- **(d) Strict monotonic order — PASS.** Document order within the stream: `MSG_A (fold1) → DECISION (in place) → MSG_B (fold2) → WORK_W (in place)`.

Decision `<article>` excerpt:

```html
<article class="msg is-activity is-decision has-tools" data-eid="activity:t1.2" data-decision="1" style="--hue: var(--accent-green);">
  …<span class="msg-badge is-decision">[决策]</span>…
  <div class="msg-text is-full">
    <div class="rich"><p><span class="lead">决策（来自用户）：采用 LRU 缓存并推迟 TTL。</span></p></div>
    <div class="rich"><ul>
      <li>选 LRU 缓存实现 <code>add()</code> 的结果缓存</li>
      <li>推迟 TTL 过期策略到下一个迭代</li>
      <li>缓存容量上限设为 1024 条</li>
    </ul></div>
  </div>
</article>
```

## Notes / caveats

- Under `--no-agents` the planner never runs, so the plain director turns A and B never settle on their own. I used `bb drop` (a legitimate human action that moves an item to `dropped`, which the frontend's `settled` predicate treats as settled) to reach the state that exercises the fold path. The decision card pins and stays in place regardless of neighbor state; dropping A/B did not alter `planner@2.why.decision`.
- Before the drops (A/B in `ready`/`waiting`), the DOM showed ZERO folds and the decision correctly in place — i.e. the decision is never folded even when nothing else is. The fold separation (b/c) is only observable once A/B are settled, which is why the drops were needed.

## Teardown

`.agents/skills/verify-blast/bin/sandbox stop` — sandbox server stopped. Production `:8765` untouched throughout.
