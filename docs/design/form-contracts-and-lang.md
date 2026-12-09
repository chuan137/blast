# Form 通用输入输出契约与 `lang` 去硬编码

**[DONE]**

代码依据：[blast/core/forms.py](../../blast/core/forms.py) · [blast/agents/prompting.py](../../blast/agents/prompting.py) · [blast/fleets/coding/fleet.yaml](../../blast/fleets/coding/fleet.yaml)。

状态：表单标签、默认值注入和通用校验已实现。语言默认值由项目配置提供，coding fleet 声明 `lang` 与 `output_lang`。
相关：[work-item-forms.md](work-item-forms.md)（§2、§4）、[form-role-fields.md](form-role-fields.md)（§2、§3.1）、[fleet-config.md](fleet-config.md)。

---

## 1. 问题与目标

对照「**Form 管硬门禁、Skill 管工作法、Harness 只留零业务语义通用原语**」的三层边界，当前 `lang` 实现与表单渲染存在四处结构性错位：

1. **Harness 与 Prompt 深度硬编码 `lang` 业务语义**：
   - `blast/core/forms.py` 硬编码 `LANG`、`LANG_FIELD` 与 `with_lang()`，并在 `items.py`、`fleet.py`、`diff_template()` 五处强行注入所有模板（连 `human` 表单都被塞入 `lang`，逼得前端 `blast/static/app/lib/thread.js:579` 写 `x.name !== 'lang'` 特判）。
   - 同一个语言要求在 5 处 Prompt 反复硬写：`blast/prompts/PROTOCOL.md:64`、`blast/prompts/WORKER.md:4`、`blast/agents/roles.py` 的 `lang_rule()`（同时 `_role_form_note()` 第 152 行专门隐藏 `lang`）、`blast/agents/prompting.py` 的 `lang_lines()`（在 worker、director、director reply 三处拼 `<language>` XML 块），以及 `comment_prompt()` 第 363–364 行的独立 `<language>` 块。
   - `blast/harness/scheduler.py:1003` 的 comment turn 直接取 `settings.lang or default_language`，忽略了提问 item 或 `human` item 上锁定的 `lang`。
2. **表单字段是“假门禁”，缺少交卷自检**：
   - `LANG_FIELD` 定义为 `fill="agent", locked=True, required=False` 且不在建表时绑定默认值。项目/全局默认语言推迟到运行期由 `effective_lang()` 临时计算，Prompt 层被迫发明“为空时叫 agent 手填 `--field lang=zh`，非空时叫它别动”的复杂话术；而一旦 creator 预填了 `lang`，同一字段会在一次 worker prompt 中重复出现 3 遍（`<form_inputs>`、`<language>`、`<own_form>`）。
   - 交卷时 `lang` 非必填且不做值校验，agent 漏填或填错不会触发任何门禁。
3. **表单输入/输出命名与渲染不对称，且 Director 缺失通用表单块**：
   - Prompt XML 标签为 `<form_inputs>` vs `<own_form>`，块标题为 `Form inputs (locked by creator):` vs `The form you fill (...)`，`item_work()` 键名为 `inputs` vs `form`，辅助函数为 `_creator_inputs()` / `input_lines()` vs `_own_form()` / `form_lines()`，语义不对称。
   - `input_lines()` 丢弃了 `Field.label`，无法让锁定输入自描述其约束含义；`director_prompt()` 与 `_director_reply_prompt()` 甚至完全没有渲染 `<form_inputs>` 和 `<own_form>`。

目标：

- **对齐表单输入与输出命名**：全链路统一为 `<form_inputs>` ↔ `<form_outputs>`（XML 标签、标题、`item_work` 字段、辅助函数与协议文案）。
- **Harness 零业务语义**：删除 `LANG` / `LANG_FIELD` / `with_lang()` 及全部 5 处 Prompt 语言特判；改为提供通用的 **Fleet `shared_fields` + `form_defaults` 注入 + 字段值校验原语（`matches` / `equals` / `boolean`）**。
- **Input + Output 双向自检（Checkbox / Value Match）**：`lang` 作为锁定输入（`form_inputs`）声明目标要求，`output_lang`（或布尔 checkbox）作为必填输出（`form_outputs`）在交卷时由 Harness 执行通用值校验。

---

## 2. 核心模型与职责边界

**[DONE]**

三层严格分工，Harness 不认识任何名为 `lang` 的字段：

| 层 | 负责什么 | 落地位置 |
| --- | --- | --- |
| **Form（硬门禁）** | 声明锁定输入字段（`fill: creator`）与交卷自检输出字段（`fill: agent, required: true` + `matches` / `equals` 门禁） | `blast/core/forms.py`、`blast/fleets/coding/fleet.yaml`、`blast/fleets/coding/roles/*/role.yaml` |
| **Role Skill（工作法）** | 角色执行与交卷步骤；无需为通用表单契约单独写语言指令 | `blast/fleets/coding/roles/<role>/skills/<name>/SKILL.md` |
| **Harness（通用原语）** | 合并 fleet `shared_fields`、建表/读取时注入 `form_defaults`、统一渲染带 `label` 的 `<form_inputs>` 与 `<form_outputs>`、`validate_form()` 执行 `matches` / `equals` 通用校验 | `blast/core/`、`blast/harness/`、`blast/agents/`、`blast/cli/` |

```text
配置入口 (settings.json / project.json / creator --field)
   │  映射为通用 form_defaults (如 {"lang": "zh"})
   ▼
建项 bind_form() / 读表 item_schema()
   │  合并 fleet.shared_fields (仅 agent 角色，不含 human)
   │  优先级：creator 显式 prefill > form_defaults
   ▼
Prompt 渲染 (worker / director / comment_turn 统一复用)
   ├── <form_inputs>   展示所有已预填锁定字段：- name: value — label
   └── <form_outputs>  展示所有待填输出字段：  - name (type, required, constraint): label
   ▼
交卷 validate_form() (exit code 3 硬门禁)
   ├── 锁定输入被篡改           → FormRejected: <name>: locked, it was set to ...
   ├── 必填自检输出缺失         → FormRejected: <name>: required, missing
   ├── matches:<ref> 不一致     → FormRejected: <name>: <val> does not match <ref> (<expected>)
   └── equals:<val> 不一致      → FormRejected: <name>: must be <expected>, got <val>
```

一句话概括：**输入字段声明约束、输出字段交卷自检、Harness 只校验字段契约，Prompt 零业务特判。**

---

## 3. 机制设计（不变量与改动细节）

**[DONE]**

### 3.1 对齐表单输入输出命名：`<form_inputs>` ↔ `<form_outputs>`

**[DONE]**

**不变量**：同一张工作项表单在 Prompt、数据结构、函数与协议文档中严格分成对称的两半——**`form_inputs`**（已锁定输入，只读）与 **`form_outputs`**（待提交输出，交卷必填/选填），同一字段绝不同时出现在两侧。

| 层面 | 现状（不对称） | 对齐后（对称） | 涉及位置 |
| --- | --- | --- | --- |
| Prompt XML 标签 | `<form_inputs>` / `<own_form>` | `<form_inputs>` / `<form_outputs>` | `blast/agents/prompting.py` |
| Prompt 块标题 | `Form inputs (locked by creator):` / `The form you fill (\`--field NAME=VALUE\` on \`blast bb report\`):` | `Form inputs (locked):` / `Form outputs (\`--field NAME=VALUE\` on \`blast bb report\`):` | `blast/agents/prompting.py` |
| `item_work()` 键名 | `work["inputs"]` / `work["form"]` | `work["form_inputs"]` / `work["form_outputs"]` | `blast/agents/prompting.py`、`tests/` |
| `item_work()` 数据形状 | `Dict[str, Any]`（丢失 `label`） / `List[Dict[str, Any]]` | 均为 `List[Dict[str, Any]]`（`Field.to_dict()` 列表，均携带 `name`、`type`、`label`、`value` 等完整元信息） | `blast/agents/prompting.py` |
| 辅助函数 | `_creator_inputs()` / `input_lines()`；`_own_form()` / `form_lines()` | `_form_inputs()` / `form_input_lines()`；`_form_outputs()` / `form_output_lines()` | `blast/agents/prompting.py` |
| 协议文案 | `locked Form inputs` / `under The form you fill`（仅在 `WORKER.md`） | 通用表单规则上收至 `PROTOCOL.md`（遵守 `<form_inputs>`、交卷填齐 `<form_outputs>`），Worker 与 Director 共用；`WORKER.md` 同步术语并去掉重复规则 | `blast/prompts/PROTOCOL.md`、`blast/prompts/WORKER.md` |

划分规则（消除重复渲染）：
- **`_form_inputs(schema)`**：收集所有 `f.fill != "person"` 且 `not _empty(f.value)` 的字段（包括 creator 显式预填以及 `form_defaults` 填充的锁定输入），保留字段完整 `to_dict()`（含 `label`、`value`）。
- **`_form_outputs(schema)`**：收集所有 `f.fill == "agent"` 且 **未处于已锁定非空状态**（`not (f.is_locked and not _empty(f.value))`）的字段。历史表单中若出现 creator 预填的 `fill="agent", locked=True` 字段，仅进入 `<form_inputs>`，不再重复出现在 `<form_outputs>`。

<a id="form-checks"></a>

### 3.2 Form 通用自检原语（零业务语义）

**[DONE]**

在 `blast/core/forms.py` 中新增三个零业务语义的通用原语，支持「双字段值比对」与「checkbox 布尔确认」两种自检模式：

1. **新增基础类型 `boolean`**：
   - `FIELD_TYPES = ("text", "choice", "number", "ref", "boolean")`。
   - `_check_scalar()` 校验 `isinstance(v, bool)`（拒绝非布尔值）。
   - `blast/cli/__init__.py` 的 `--field NAME=VALUE` 解析：在已知目标字段类型为 `boolean` 时，将 `"true"` / `"false"`（不区分大小写）解析为 `bool`（不全局劫持 `text` 字段的 `"true"` 字符串）；`--form-json` 原生支持 JSON 布尔值。
2. **新增 `Field.matches: Optional[str] = None`（跨字段值比对）**：
   - 合法性校验（`Field.__post_init__` / 模板构建时）：`matches` 必须为合法字段名且不能指向自身；若用于模板/schema，目标字段必须存在于同一表单中（或在 `validate_form` 发现目标字段不存在于 schema 时报 schema 错误）。
   - `validate_form(..., complete=True)` 运行期规则：
     - 仅当目标字段在合并后的 `form` 中**非空**（`not _empty(form.get(f.matches))`）时触发比对；若目标字段为空，则跳过 `matches` 校验（字段自身的 `required` 仍独立生效）。
     - 若 `form.get(f.name) != form.get(f.matches)`，追加错误：`f"{f.name}: {form.get(f.name)!r} does not match {f.matches} ({form.get(f.matches)!r})"`。
     - 当 `f.required` 为真且 `f.name` 缺失、而目标字段非空时，错误提示附带目标值：`f"{f.name}: required, missing (must match {f.matches}={form.get(f.matches)!r})"`。
3. **新增 `Field.equals: Any = None`（定值门禁，服务 checkbox 自检）**：
   - 支持与 `boolean` / `text` / `choice` / `number` 配合，例如 `type: boolean, required: true, equals: true`（或 `type: choice, options: ["yes", "no"], equals: "yes"`）。
   - `validate_form(..., complete=True)` 运行期规则：当 `f.equals is not None` 且字段已填值不等于 `f.equals` 时，追加错误：`f"{f.name}: must be {f.equals!r}, got {form.get(f.name)!r}"`；缺失且 `required=True` 时提示 `f"{f.name}: required, missing (must be {f.equals!r})"`。

Prompt 渲染（`form_output_lines`）：
- 自动在类型标注括号中展示约束，零业务文案硬编码：
  - `matches="lang"` → `- \`output_lang\` (text, required, matches \`lang\`): ...`
  - `equals=True` → `- \`lang_checked\` (boolean, required, must be true): ...`

### 3.3 Fleet `shared_fields` 与通用 `form_defaults` 注入

**[DONE]**

彻底移除 `blast/core/forms.py` 中的 `LANG`、`LANG_FIELD`、`with_lang()` 与 `diff_template()` 里的 `n != LANG` 特判：

1. **Fleet 声明 `shared_fields`**：
   - `blast/schemas/fleet.blast-v1.schema.json` 与 `blast/core/fleet.py`（`FleetDef`、`_KNOWN_FLEET_KEYS`、`make_fleet_snapshot`、`fleet_from_snapshot`）新增可选键 `shared_fields: Tuple[Field, ...] = ()`。
   - 继承规则：子 fleet 通过 `extends` 继承父 fleet 的 `shared_fields`（同名字段子覆写父），可按角色覆写（若某角色自身的 `form.fields` 定义了同名字段，角色自身定义优先）。
   - 作用域：`FleetDef.templates()` 仅将 `shared_fields` 合入 **fleet 中定义的 agent 角色模板**（`director` 与 `worker`）；`human` 角色模板不再自动追加 `shared_fields`，彻底避免污染人机交互提问卡。
   - 顺序：输出自检字段（如 `output_lang`）可排在角色表单前端或声明顺序位置，保证 agent 构造报告时第一时间看到。
2. **通用 `form_defaults: Optional[Mapping[str, Any]] = None` 原语**：
   - 提供单一辅助函数 `apply_form_defaults(fields: Sequence[Field], defaults: Optional[Mapping[str, Any]]) -> Tuple[Field, ...]`（`blast/core/forms.py`）：
     - 仅对 `f.fill == "creator"` 且当前 `_empty(f.value)` 且 `f.name in defaults` 且 `not _empty(defaults[f.name])` 的字段，通过 `prefill_schema` 绑定默认值。
     - 忽略 `defaults` 中不属于当前 schema 的键（因此对 `human` 表单或自定义精简表单天然无副作用）。
   - **落盘与兜底策略（单一真相源 + 向后兼容）**：
     - **新建项落盘**：`BlastEngine.add_items()`、`report_item()`（含 `--items`）、`yield_items()` 以及 handler 自动添加 director 项时，从项目/全局配置构造 `form_defaults` 传入 `bind_form(..., form_defaults=defaults)`，将生效默认值直接写入 `ITEM.form`（creator 显式传入的值始终优先）。
     - **旧项兜底**：对变更前已存在板面、尚未落盘默认值的 `open` 项，`item_work()` 与 `report_schema()` 在读取时同样调用 `apply_form_defaults()` 补齐未填的 `fill="creator"` 字段，保证平滑过渡。
3. **保留既有用户配置入口（对外零破坏）**：
   - `settings.json` 的 `lang`、`project.json` 的 `lang`、CLI `blast set --lang / --unset-lang`、HTTP `/api/projects/config` 与 Dashboard Settings 页面保持原样。
   - 在边界处通过单一函数 `project_form_defaults(home, project) -> Dict[str, Any]`（当前返回 `{"lang": settings.lang or default_language(home)}`）翻译为通用 `form_defaults` 字典，传给引擎、调度器与 CLI。Harness 内部其余路径只认 `form_defaults`，不再出现 `project_lang` 参数。

### 3.4 统一渲染、协议上收与边界闭环

**[DONE]**

**注入边界**：`<form_inputs>` 与 `<form_outputs>` 属于工作项的一等任务数据，由 Harness 机械注入每个 item 的首轮 user prompt（开工即见，零额外 `blast bb show` 轮次）。**Role Prompt 与 Skill 不写任何“去读表单”或具体字段（如 `lang`）的指令**；静态协议仅在所有角色共用的 `PROTOCOL.md` 中保留一条零业务语义的通用表单规则。

1. **通用表单协议上收至 `PROTOCOL.md`**：
   - `director_system()` 加载 `PROTOCOL.md` 但不加载 `WORKER.md`；Director 接入表单后，将 `PROTOCOL.md:64` 的 `Language (lang)` 专条替换为一条零业务语义的通用条款：遵守 `<form_inputs>` 中所有锁定输入约束，提交 `blast bb report` 前完成 `<form_outputs>` 中的必填字段（`--field NAME=VALUE`）。
   - `WORKER.md` 删除第 4 行 `Language` 专条，第 11 行将 `The form you fill` 对齐为 `Form outputs`，不再在多份协议中重复表单规则。
2. **`<form_inputs>` 渲染带 `label`（自描述契约）**：
   - `form_input_lines()` 统一渲染每个输入字段：
     ```text
     Form inputs (locked):
     - files: blast/core/forms.py, tests/test_forms.py — Files to change.
     - lang: zh — Required language for summary, points, attachments, and text fields (keep code, paths, identifiers, and choice values unchanged).
     ```
   - 多行值保持缩进格式，首行附带 `label`（无 `label` 时省略 ` — ...`）。
3. **Director（Planner）接入 `<form_inputs>` 与 `<form_outputs>`**：
   - `director_prompt()` 与 `_director_reply_prompt()`（首次会话）与 `worker_prompt()` 一样渲染 `<form_inputs>` 和 `<form_outputs>`。
   - `plan_rules()`（`blast/agents/roles.py`）：删除 `lang_rule()` 以及 `_role_form_note()` 第 152 行的 `if f.name == LANG: continue`。改为通用逻辑：
     - `_role_form_note()` 列出角色自有字段（跳过已在 fleet 级别统一列出的 `shared_fields`，避免每个角色重复抄一遍）；
     - 若 fleet 定义了 `shared_fields`，`plan_rules()` 尾部追加一行通用摘要，例如：
       `Shared form fields (all roles): lang[creator] (default: zh), output_lang*`
     - 完全零业务语义，未来新增任何共享字段自动生效。
4. **Comment Turn 复用 `<form_inputs>` 并修复现有 Bug**：
   - `comment_work()`（`blast/core/items.py`）增加通用 `form_inputs`：优先取当前 question item 自身的 `_form_inputs()`，若无则继承其提问项 `by` 的 `_form_inputs()`，再按 `form_defaults` 兜底（只取 `shared_fields` 中 `fill="creator"` 的输入）。
   - `comment_prompt()` 删除第 363–364 行的 `<language>` 块；首轮（`not ctx.resume`）若存在 `work["form_inputs"]`，直接注入通用 `<form_inputs>` 块。
   - 效果：既删掉专用 `<language>` 提示，又修复了 `scheduler.py:1003` 忽略 item 级预填 `lang` 的 Bug。
5. **前端去特判**：
   - `blast/static/app/lib/thread.js:579` 将：
     ```js
     const card = human && !!(it.form && (it.form.fields || []).filter(function(x) { return x.name !== 'lang'; }).length);
     ```
     改为零业务语义判断（检查是否存在非 `creator` / `fill === 'person'` 的待填字段，同时兼容旧记录里残留的 `lang`）：
     ```js
     const card = human && !!(it.form && (it.form.fields || []).some(function(x) { return (x.fill || 'person') === 'person' && x.name !== 'lang'; }));
     ```
     （待旧数据不再需要兼容后可进一步简化为只判断 `x.fill === 'person'`。）

### 3.5 `lang` 在 `coding` Fleet 中的具体声明

**[DONE]**

在 `blast/fleets/coding/fleet.yaml` 中声明（`BUILTIN_TEMPLATES` 同步内置，作为无 fleet 时的回退）：

```yaml
shared_fields:
  - name: lang
    type: text
    fill: creator
    label: Required language for summary, points, attachments, and text fields (keep code, paths, identifiers, and choice values unchanged).
  - name: output_lang
    type: text
    fill: agent
    required: true
    matches: lang
    label: Actual language used in your summary, points, attachments, and text fields.
```

> **备选 Checkbox 形态（同样由同一组原语支持）**：若某定制 fleet 偏好布尔勾选自检，只需把第二个字段写成：
> ```yaml
> - name: lang_confirmed
>   type: boolean
>   fill: agent
>   required: true
>   equals: true
>   label: Confirm summary, points, attachments, and text fields are written in the required `lang`.
> ```
> 默认 `coding` fleet 推荐 `output_lang` + `matches: lang`：模型必须读取 `<form_inputs>` 中的目标值并显式回填，自检强度高于固定 `true` 勾选框。

---

## 4. 关键场景走查

**[DONE]**

| 场景 | 输入状态 | Prompt 注入块 | 交卷行为与门禁结果 |
| --- | --- | --- | --- |
| **正常项（走项目默认 `zh`）** | `project.lang = "zh"`，creator 未指定 `lang` | `<form_inputs>` 含 `lang: zh — ...`；`<form_outputs>` 含 `output_lang (text, required, matches lang)` + 角色字段；**无 `<language>` 块** | 传 `--field output_lang=zh` → 通过，REPORT `form` 同时记录 `lang: "zh"` 与 `output_lang: "zh"` |
| **单项覆写语言（`German`）** | `project.lang = "zh"`，creator 预填 `form: {"lang": "German"}` | `<form_inputs>` 含 `lang: German — ...`；`<form_outputs>` 要求 `output_lang` 匹配 `lang` | 传 `--field output_lang=German` → 通过；传 `zh` → `exit code 3` 拒写：`output_lang: 'zh' does not match lang ('German')` |
| **漏填自检输出** | `lang = "zh"` | 同上 | 未传 `--field output_lang` → `exit code 3` 拒写：`output_lang: required, missing (must match lang='zh')` |
| **篡改锁定输入** | `lang = "zh"` | 同上 | 传 `--field lang=en` → `exit code 3` 拒写：`lang: locked, it was set to 'zh'` |
| **Planner（Director）交卷** | `project.lang = "zh"` | 首次会话注入 `<form_inputs>`（`lang: zh`）+ `<form_outputs>`（`output_lang`）；`<board_rules>` 展示 `Shared form fields` | Planner `blast bb report --items ... --field output_lang=zh` → 通过；漏填或填错语言同样 `exit code 3` 拒写 |
| **Comment Turn（`human` 提问追问）** | `explorer` 项预填 `lang = "en"`（项目默认 `zh`），`ask` 出 `human` 子项 | 首轮 `<form_inputs>` 继承 `by` 项的 `lang: en — ...`；无 `<language>` 块；`human` 表单自身不含 `lang`/`output_lang` | Agent 以英文回复，无表单交卷；修复旧版误切回 `zh` 的 Bug |
| **零自定义字段的普通 `human` 提问** | `blast bb ask "怎么选？"` | — | `human` 表单 `fields` 为空，前端直接渲染自由回复框而非表单卡片 |
| **无 `shared_fields` 的自定义 Fleet / 旧任务回放** | 表单不含 `lang` / `output_lang` | `<form_inputs>` 与 `<form_outputs>` 仅渲染实际存在的字段；全空时省略对应块 | 校验按各自 schema 正常通过，完全向后兼容 |
| **带 `boolean` + `equals: true` 的自定义自检字段** | 某角色定义 `verified_tests: boolean, required: true, equals: true` | `<form_outputs>` 展示 `verified_tests (boolean, required, must be true)` | 传 `--field verified_tests=true` 通过；传 `false` → `exit code 3`：`verified_tests: must be True, got False` |

---

## 5. 删减与清理清单

**[DONE]**

| 类别 | 移除内容 | 精确位置 |
| --- | --- | --- |
| **Prompt 规则** | `* **Language (lang)**...` 专条（替换为 1 条零业务语义通用表单条款：遵守 `<form_inputs>`、交卷填齐 `<form_outputs>`，覆盖 Worker 与 Director） | `blast/prompts/PROTOCOL.md:64` |
| **Prompt 规则** | `* **Language**: When the prompt states a language...` 专条；同步将 `The form you fill` 改为 `Form outputs`，去掉与 `PROTOCOL.md` 重复的通用表单说明 | `blast/prompts/WORKER.md:4,11` |
| **Prompt 组装** | `lang_lines()`、`effective_lang()`、`<language>` XML 块（worker / director / director reply / comment turn 共 4 处）、`work["lang"]`、`work["lang_locked"]` | `blast/agents/prompting.py:103,110-115,363-364,540-548,607-609,858-860,914-916` |
| **Prompt 组装** | 旧命名 `_creator_inputs`、`input_lines`、`_own_form`、`form_lines`、`<own_form>`、`work["inputs"]`、`work["form"]` | `blast/agents/prompting.py`（替换为 `_form_inputs`、`form_input_lines`、`_form_outputs`、`form_output_lines`、`<form_outputs>`、`work["form_inputs"]`、`work["form_outputs"]`） |
| **Director 规则** | `lang_rule()`、`_role_form_note()` 中的 `if f.name == LANG: continue`、对 `project_lang` / `default_language` 的直接导入 | `blast/agents/roles.py:33-35,152-153,187-194,207,221` |
| **Form 硬编码** | `LANG`、`LANG_FIELD`、`with_lang()`、`diff_template()` 的 `n != LANG` 特判、`items.py` 与 `fleet.py` 对 `with_lang` 的全部调用 | `blast/core/forms.py:270-288,359,386`、`blast/core/items.py:40,1396,1400`、`blast/core/fleet.py:38,157,248` |
| **Scheduler / CLI** | `scheduler.py` 与 `cli/__init__.py` 中直传 `project_lang=` 与手写 `work["lang"] = ...` | `blast/harness/scheduler.py:905,1003`、`blast/cli/__init__.py:1085-1087`（现由 `blast/cli/comm.py` 的工作项展示与 scheduler 注入 `form_defaults`） |
| **前端特判** | 消除对新 `human` 项塞入 `lang` 的根源，简化 `thread.js:579` 判断逻辑 | `blast/static/app/lib/thread.js:579` |

---

## 6. 回归测试与实施顺序

**[DONE]**

每一步单独提交，执行对应 `pytest` 用例（`tests/test_forms.py`、`tests/test_lang.py`、`tests/test_fleet.py`、`tests/test_prompting.py`、`tests/test_roles.py`、`tests/test_items.py`、`tests/test_cli.py`、`tests/test_scheduler.py`、`tests/test_runs.py`、`tests/integration/test_dashboard_js.py`）。

### 必补验收测试

**[DONE]**

1. **Form 原语**：`boolean` 类型校验与 CLI `--field flag=true/false` 解析；`matches` 在目标字段非空时匹配通过、不匹配拒写、漏填提示目标值、目标为空时跳过；`equals` 匹配通过与不匹配拒写；无效 `matches`（指向自身或未知字段）建表报错。
2. **Fleet `shared_fields` 与 `form_defaults`**：`coding` fleet 所有 agent 角色（含 `planner`）继承 `lang` + `output_lang`；`human` 模板不含 `shared_fields`；`extends` 继承与角色同名覆写；snapshot 序列化与摘要往返一致；`apply_form_defaults()` 仅填未设置的 `fill="creator"` 字段且不覆写 creator prefill。
3. **命名与渲染对齐**：worker 与 director（含 reply 分支）首轮均注入对称的 `<form_inputs>`（带 `label`）和 `<form_outputs>`（带 `matches`/`equals` 提示），且绝不出现 `<language>` 或 `<own_form>`；creator 预填的 locked 字段只出现在 `<form_inputs>` 不重复出现在 `<form_outputs>`。
4. **Comment Turn 继承与修复**：`by` 项预填 `lang="en"` 而项目默认 `lang="zh"` 时，comment turn 首轮 `<form_inputs>` 显示 `lang: en`（修复旧 Bug）；无 `by` 或 `by` 未设时回退到 `form_defaults`。
5. **端到端门禁**：`report_item` 提交 `output_lang` 匹配 `lang` 成功，漏填或填错语言返回 `ItemRejected`（CLI `exit code 3`）；`PROTOCOL.md` 与 `WORKER.md` 不含语言专条。
6. **兼容与前端**：旧格式不含 `output_lang` 的自定义/历史表单正常校验与 `bb show`；普通 `human` 提问卡 `fields` 为空，前端 `fields.mjs` / `settings_page.mjs` / `thread.js` 集成测试全过。

### 实施顺序

**[DONE]**

1. **Form 通用原语（§3.2）**：在 `blast/core/forms.py` 新增 `boolean`、`Field.matches`、`Field.equals` 与 `apply_form_defaults()`；在 `blast/cli/__init__.py` 支持 `boolean` 字段 CLI 解析；补 `tests/test_forms.py` 单测。
2. **Fleet `shared_fields` 与移除 `with_lang`（§3.3 + §3.5）**：扩展 `fleet.blast-v1.schema.json`、`blast/core/fleet.py`（含 snapshot）、`blast/fleets/coding/fleet.yaml` 与 `BUILTIN_TEMPLATES`；移除 `LANG` / `LANG_FIELD` / `with_lang()`；在 `blast/core/projects.py` 增加 `project_form_defaults()` 并在 `bind_form` / `report_schema` / `BlastEngine` 接入 `form_defaults`。
3. **对齐 `<form_inputs>` / `<form_outputs>` 与清零 Prompt 特判（§3.1 + §3.4）**：重构 `blast/agents/prompting.py`（重命名与带 `label` 渲染、director 接入、comment turn 继承 `form_inputs`、删除 `<language>` / `lang_lines` / `effective_lang`）、`blast/agents/roles.py`（删除 `lang_rule` 与 `LANG` 特判，改为 `Shared form fields` 通用摘要）、`blast/harness/scheduler.py`、`blast/prompts/PROTOCOL.md` 与 `blast/prompts/WORKER.md`。
4. **前端清理、测试迁移与规范同步（§5）**：更新 `blast/static/app/lib/thread.js`、重写 `tests/test_lang.py` 并同步 `tests/test_prompting.py`、`tests/test_roles.py`、`tests/test_fleet.py`、`tests/test_scheduler.py`、`tests/test_runs.py`、`tests/test_cli.py`；同步更新 [work-item-forms.md](work-item-forms.md) §4。
