// 红灯测试：隐藏瞬态规划轮次 (quietRows) + 底部状态条 (#live-activity-strip)
// Minimal focused tests for:
// A: quietRows() logic - must hide director blocks without substance
// B: renderStickyStatusBar() - must show elapsed time and queue count
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const S = process.env.STATIC;

// Initialize the DOM globally first
import { JSDOM } from 'jsdom';
const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window;
globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) {
  globalThis[k] = dom.window[k];
}

// Load modules
await import(S + '/app/index.js');
const L = await import(S + '/app/lib/index.js');
const topicModule = await import(S + '/app/topic.js');

const quietFailures = [];
const statusBarFailures = [];

// ============ BEHAVIOR A: quietRows() - Core logic tests ====================

// Test the quietRows function directly with mock blocks
function testQuietRowsLogic() {
  const { quietRows } = topicModule;

  // Helper: create a mock block model
  const block = (key, role, activity, st, opts = {}) => ({
    key: { model: { key } },
    model: {
      block: {
        kind: 'story',
        model: {
          key,
          role,
          activity,
          st,
          question: null,
          progress: false,
          running: false,
          decisions: null,
          bodyFields: null,
          eventLabel: null,
          ...opts
        }
      }
    }
  });

  const task = { director: 'planner' };

  // --- Test 1: planned queued planner without substance → MUST be quiet
  try {
    const blocks = [block('p1', 'planner', 'request', 'planned', { queued: true })];
    const quiet = quietRows(blocks, task);
    assert.ok(quiet.has(blocks[0]), 'planned queued planner without substance should be quiet');
  } catch (e) {
    quietFailures.push(`- 1. planned queued: ${e.message.split('\n')[0]}`);
  }

  // --- Test 2: running planner without substance/progress/running flag → MUST be quiet (RED)
  try {
    const blocks = [block('p2', 'planner', 'request', 'running', { running: false, progress: false })];
    const quiet = quietRows(blocks, task);
    // THIS SHOULD PASS but currently fails - m.running is false so quietRows doesn't hide it
    assert.ok(quiet.has(blocks[0]), 'running planner without progress should be quiet (CURRENTLY RED)');
  } catch (e) {
    quietFailures.push(`- 2. running without progress: ${e.message.split('\n')[0]}`);
  }

  // --- Test 3: done planner without substance → MUST be quiet
  try {
    const blocks = [block('p3', 'planner', 'decision', 'done')];
    const quiet = quietRows(blocks, task);
    assert.ok(quiet.has(blocks[0]), 'done planner without substance should be quiet');
  } catch (e) {
    quietFailures.push(`- 3. done without substance: ${e.message.split('\n')[0]}`);
  }

  // --- Test 4: planner with decisions → MUST NOT be quiet
  try {
    const blocks = [block('p4', 'planner', 'request', 'done', { decisions: [{ key: 'd1' }] })];
    const quiet = quietRows(blocks, task);
    assert.ok(!quiet.has(blocks[0]), 'planner with decisions should NOT be quiet');
  } catch (e) {
    quietFailures.push(`- 4. with decisions: ${e.message.split('\n')[0]}`);
  }

  // --- Test 5: planner with question → MUST NOT be quiet
  try {
    const blocks = [block('p5', 'planner', 'ask', 'done', { question: { text: 'Q?' } })];
    const quiet = quietRows(blocks, task);
    assert.ok(!quiet.has(blocks[0]), 'planner with question should NOT be quiet');
  } catch (e) {
    quietFailures.push(`- 5. with question: ${e.message.split('\n')[0]}`);
  }

  // --- Test 6: blocked note → MUST NOT be quiet
  try {
    const blocks = [block('p6', 'planner', 'note', 'done', { eventLabel: '受阻' })];
    const quiet = quietRows(blocks, task);
    assert.ok(!quiet.has(blocks[0]), 'blocked note should NOT be quiet');
  } catch (e) {
    quietFailures.push(`- 6. blocked note: ${e.message.split('\n')[0]}`);
  }
}

testQuietRowsLogic();

// ============ BEHAVIOR B: fmtSpan + Queue count ====================

// --- Test 8: fmtSpan must format elapsed time correctly
try {
  const result = L.fmtSpan(121);
  assert.equal(result, '2m 1s', `fmtSpan(121) should be "2m 1s", got "${result}"`);
} catch (e) {
  statusBarFailures.push(`- 8. fmtSpan format: ${e.message.split('\n')[0]}`);
}

// The real renderStickyStatusBar(), cut out of the page's inline script
const page = readFileSync(S + '/dashboard.html', 'utf8');
const source = page.slice(page.indexOf('function renderStickyStatusBar'), page.indexOf('function tickElapsed'));
const bar = document.createElement('div');
bar.id = 'live-activity-strip';
document.body.appendChild(bar);
const render = new Function('task', 'fmtSpan', 'directorOf', 'costFact', 'escapeHtml', 'currentItemKey', 'currentViewMode',
  source + '\nrenderStickyStatusBar(task);');
const draw = task => render(task, L.fmtSpan, L.directorOf, () => null, s => String(s), null, 'THREAD');

// --- Test 9: running shows role, elapsed time and the queued planner rounds
try {
  draw({
    items: [
      { key: 'p0', role: 'planner', state: 'running', headline: 'Plan it' },
      { key: 'p1', role: 'planner', state: 'planned', queued: true },
      { key: 'p2', role: 'planner', state: 'planned', queued: true },
      { key: 'w1', role: 'worker', state: 'planned', queued: true },
    ],
    active_run: { item: 'p0', role: 'planner', started_at: Date.now() / 1000 - 121 },
  });
  assert.equal(bar.textContent, 'planner 正在执行 Plan it · 2m 1s · 2 项排队中');
  assert.ok(!bar.classList.contains('hidden'));
} catch (e) {
  statusBarFailures.push(`- 9. queue count in bar: ${e.message}`);
}

// --- Test 10: no queue text when nothing is queued; an idle task hides the bar
try {
  draw({ items: [], active_run: { item: 'p0', role: 'planner', started_at: Date.now() / 1000 - 5 } });
  assert.doesNotMatch(bar.textContent, /排队/);
  draw({ items: [], timeline_status: { state: 'done' } });
  assert.ok(bar.classList.contains('hidden'));
} catch (e) {
  statusBarFailures.push(`- 10. empty queue: ${e.message}`);
}

// ============ Output results ====================

if (quietFailures.length) {
  console.error('QUIET ROWS RED (missing behavior):\n' + quietFailures.join('\n'));
}

if (statusBarFailures.length) {
  console.error('STATUS BAR RED (missing behavior):\n' + statusBarFailures.join('\n'));
}

if (quietFailures.length || statusBarFailures.length) {
  process.exitCode = 1;
} else {
  console.log('QUIET ROWS AND STATUS BAR OK');
}
