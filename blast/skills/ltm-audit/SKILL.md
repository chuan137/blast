# LTM Audit Skill

审计 lead learning 的效果：gate 保留率、drop 原因分类、候选记忆质量、费用估算。

## 执行步骤

### 1. 读账本

运行以下命令，收集最近处理的 lead turn：

```bash
uv run python -m blast.cli learn status --json
```

再读 result 文件，提取每个 turn 的 gate 结果：

```bash
python3 -c "
import json, os
from pathlib import Path

state_dir = Path(os.environ.get('BLAST_HOME', Path.home() / '.blast')) / 'pipelines-state/ltm/pipeline/units'
results = []
for f in sorted(state_dir.glob('*.result.json')):
    d = json.load(f.open())
    gate = d.get('gate') or {}
    costs = d.get('costs') or []
    total_cost = sum(c.get('cost_usd', 0) for c in costs)
    results.append({
        'unit': f.stem.replace('.result', ''),
        'keep': gate.get('keep'),
        'reason': gate.get('reason', ''),
        'cost_usd': total_cost,
        'has_outputs': d.get('outputs') is not None,
    })

kept = [r for r in results if r['keep']]
dropped = [r for r in results if r['keep'] is False]
total_cost = sum(r['cost_usd'] for r in results)

print(f'总计: {len(results)} turns')
print(f'keep: {len(kept)}  drop: {len(dropped)}')
print(f'保留率: {len(kept)/len(results)*100:.1f}%' if results else '保留率: -')
print(f'总费用: \${total_cost:.4f}  平均: \${total_cost/len(results):.5f}/turn' if results else '')
print()
print('=== DROP 原因（最近 20 条）===')
for r in dropped[-20:]:
    print(f'  {r[\"unit\"]}: {r[\"reason\"]}')
if kept:
    print()
    print('=== KEEP 的 turn ===')
    for r in kept:
        print(f'  {r[\"unit\"]}: {r[\"reason\"]}')
"
```

### 2. 读 staging 候选记忆

```bash
uv run python -m blast.cli mem staging --json
```

### 3. 分析并输出报告

根据上面的数据，输出以下报告：

---

**LTM Lead 效果报告**

**基本统计**
- 处理 turn 数、keep/drop 数量、保留率
- 总费用、每 turn 平均费用

**Drop 原因分类**
把 drop reason 归类，例如：
- 设计讨论/未决提案
- agent 自己的说明
- 任务内容（非跨任务）
- 其他

**Gate 判断评估**
- 有没有明显应该 keep 但被 drop 的？（用户明确的偏好、跨任务的决策）
- 有没有应该 drop 但被 keep 的？
- gate prompt 是否需要调整

**Staging 候选记忆质量**（如果有）
- 每条记忆的 summary 是否清晰、category 是否准确
- 有没有重复或低质量的

**结论**
- 整体效果：好/一般/需要调整
- 建议调整的地方（如果有）

---

## 注意

- 这是手动触发的质量检查，不写 board、不改配置
- 如果 staging 为空，说明目前所有 turn 都被 gate drop，重点看 drop 原因是否合理
- gate 标准很严（只保留用户明确要求和有测量结果的运行故障），保留率低是正常的
