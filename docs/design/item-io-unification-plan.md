# Plan A · 统一 Item 输入与输出

从当前 main 独立交付。保留单个持久 director、HUMAN_REPLY、WAKE、会话恢复和 conv.js。[Plan B · 每轮独立 Director Item](per-turn-director-items-plan.md) 在本计划交付后实施。暂缓 Plan B 不影响本计划上线。

规范归属见 [工作项](work-items.md)、[表单](work-item-forms.md) 和 [统一视图](work-item-ui-unification.md)。以下阶段依次实施，定向验证通过后分别提交。

## 1. 统一契约

| 区块 | 内容 | 写入者 |
|---|---|---|
| `input_prompt` | Markdown 指令，包含原有标题、目标和约束 | 创建者 |
| `input_form` | 创建时绑定的结构化输入，执行期间只读 | 创建者 |
| `output_form` | 回答、执行结果和委派结果 | 执行者或委派结算逻辑 |

任务级声明不变。Item 的 `refs`、`after`、层级和路由继续独立存储。`REPORT.form` 承载本轮输出值，保留原有 summary、Git、产物引用和关闭信息。无角色容器展示子项汇总，不要求执行者填写表单。

## 2. 实施顺序

### A1 · 建立兼容读路径

- 在 `blast/core/common.py` 增加 `validate_input_prompt()` 和 `item_headline()`。新指令最多 4,000 字符。标题取首个非空行，去掉 Markdown 标题或列表前缀，截到 120 字符，空值回退到 item key。
- 在 `blast/core/items.py` 的 `Item.from_record()` 统一读取两种格式。旧记录按标题、目标、约束列表的顺序用空行拼接，省略空段，保留全文。历史读取不执行新长度限制。
- 在 `blast/core/forms.py` 的 `FormSpec` 集中解析旧扁平表单、v1/v2 自定义字段、模板、差异、默认值和预填值。先解析再按填写方拆分，保留字段顺序和类型。由 Item 传入角色上下文。
- 暂留旧构造参数、访问器和写出格式。新旧参数同时提供时按规范化结果比对，冲突则报错。

**验收**　等价的新旧记录产生相同的三段内容。旧构造、旧日志回放和现有写入测试继续通过。

### A2 · 统一执行者校验

- 更新 `todo_fields()`、`answer_fields()`、CLI 的 `questions_to_fields()` 和人工卡片创建逻辑。问题、Checklist 和自定义回答字段使用 `fill="output"`。仅对旧 human 字段将 `fill="person"` 或显式解锁的 input 转为 output，保留锁定上下文。
- 在 `blast/core/blackboard.py` 统一 `_check_envelope()`、`check_human_item()`、`_merge_checks()` 和报告校验。使用 `filler="output"`，增量勾选按 `complete=False` 合并，提交时检查必填项。更新完成判定和摘要。
- 保留拒绝、可选答案、预选项、选项备注、文件和已提交只读状态。同步调整当前表单投影与卡片识别，使新旧 human 卡在切换期间均可操作。
- `bind_form()` 将创建者的 review、tdd 等开关绑定到对应 role 字段。执行结果保留角色、子项、报告和裁决。保留字段名收敛到 `input_prompt`、`summary`、`refs`，嵌套表单中的 title、goal、constraints 按普通字段解析。

**验收**　旧卡片可继续勾选、提交或拒绝。创建者输入不可被报告改写，委派、汇总和路由测试通过。

### A3 · 迁移调用方，再切换写入

- 先迁移 `item_work()`、上游报告展开、flowspec、委派、调度器批次比较和直接读取字典的调用方。仪表盘旧投影也从规范读路径取值。检查 buddy 流程和模板对结构化约束的依赖。
- 更新 `bb add`、`--items`、`yield`、`ask` 和 `bb show`。旧 CLI 参数和 JSON 继续可用。更新 worker 与 director 提示词、协议、角色模板及 Stop hook，保留现有 planner 消息和唤醒分支。
- 最后切换 `Item.to_fields()`。新 ITEM 写入三段结构和原有元数据。自定义表单保存字段定义和创建时绑定值，模板继续引用 `template` / `template_diff`。执行结果由报告或现有增量事件提供。

**验收**　旧任务可追加新格式 Item 并执行、交付和回放。CLI、提示词与报告对同一 Item 的输入和必填输出描述一致。

### A4 · 统一 Dashboard API

在 `blast/dashboard.py` 的 `_form_view()` 和 `items_view()` 中增加以下投影，同时保留原有身份、层级、状态和统计字段。

```json
{
  "headline": "...",
  "input_prompt": "...",
  "refs": [],
  "input_form": { "fields": [], "values": {} },
  "output_form": { "fields": [], "values": {} },
  "output": {
    "title": "...", "points": [], "refs": [], "git": {},
    "declined": false, "items": [], "close": null
  }
}
```

当前视图展示当前进度或最新结果，选中历史轮次时只取该轮报告及其附件。保留 `/api/items/check` 和 `/api/items/report` 的提交接口，校验等待人工、任务计数、容器和线程汇总。前端切换前暂留旧投影别名。

**验收**　对空表单、部分填写、已完成和多轮记录比较新旧夹具的 API 输出。历史轮次不得混入后续答案或 Diff。

### A5 · 共享渲染并清理过渡层

在 `blast/static/app/lib/item-io.js` 提供纯函数 `itemIO(item, turnReport?)`，在 `blast/static/app/item-io.js` 提供 `InputPrompt`、`InputForm`、`OutputForm`。复用现有编辑控件、校验和提交行为。空区块仅在表达等待或未填写状态时显示。

| 视图 | 验收内容 |
|---|---|
| Main Timeline | 紧凑指令、非空输入摘要、输出或可编辑人工卡。现有 planner 会话布局保持不变 |
| Item Thread | 完整输入、引用、依赖，每一轮独立显示回答与结果 |
| Right Inspector | 所选 Item 或轮次的全部字段，包括 body、chip、提示词快照、文件和 Git |
| Changes Diff | 关联同一 Item、标题、执行者和对应轮次的变更 |
| `bb show` | 三段内容、状态、引用和结果与界面一致 |

迁移 story.js、item-view.js、right-timeline.js、question-card.js 和对应模型。移除重复的 HumanAnswers、qaAnswers、humanAnswerParts 和隐藏完整输出的过滤逻辑。登记模块预加载。迁完调用方和测试后删除临时内部访问器与投影别名，保留历史读取及旧 CLI 输入。同步更新本页所列规范。

**验收**　同一条输入或回答在同一视图只出现一次。已有 planner 对话、关闭卡和 ticker 回归测试通过。

## 3. 验证与交付

A1–A2、A3、A4–A5 分别运行以下对应测试组，涉及跨层行为时同时运行相关组。

```bash
uv run pytest tests/test_forms.py tests/test_formspec.py tests/test_form_scenarios.py tests/test_human_checklist.py tests/test_items.py tests/test_blackboard.py

uv run pytest tests/test_prompting.py tests/test_cli.py tests/test_handlers.py tests/test_scheduler.py tests/test_planner_close.py tests/test_dashboard.py

uv run pytest -m "" tests/integration/test_dashboard_js.py tests/integration/test_dashboard_dom.py tests/integration/test_conversations_js.py
```

补充成对的新旧记录夹具，覆盖长指令、字段名冲突、空表单、锁定输入、部分勾选、拒绝、委派、文件、容器和多轮历史。在隔离的 verify-blast 沙箱中用同一任务对照上表五个视图，保存截图和 CLI 输出。包含多次消息及自主唤醒的单个 planner，确认生命周期未变。

交付前运行 `uv run pytest -m "" -q`。记录通过的提交作为 Plan B 基线。整个过程无需改写历史 `board.jsonl`。
