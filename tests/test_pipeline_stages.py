"""Declared stages: stage conditions, the builtin registry, and loading a skill's stages.

Unit layer. The new modules (blast.pipeline.conditions, blast.pipeline.builtins) are imported
inside each test through ``module()``, which asserts they exist first, so a missing module fails
with an assertion message instead of a collection error. The skill tests build a demo skill under
``<home>/pipelines/demo/`` in the declared shape (design: docs/design/pipeline-skills.md).

Tests for the strict ltm shape live in test_pipeline_skill.py and are not repeated here.
"""
import copy
import dataclasses
import re
import importlib
import importlib.util
import uuid

import pytest
import yaml

pytestmark = pytest.mark.unit

NAMES = {"pre", "gate", "main"}

GATE_TEXT = "gate prompt for the demo skill"
MAIN_TEXT = "writer prompt for the demo skill"
SCRIPT_TEXT = "#!/bin/sh\nexit 0\n"

GATE_FORM = {"schema_version": 2, "fields": {
    "input": [{"name": "turn", "type": "record", "from": "source", "required": True}],
    "output": [{"name": "verdict", "type": "choice", "options": ["keep", "drop"], "required": True},
               {"name": "reason", "type": "text"}]}}
MAIN_FORM = {"schema_version": 2, "fields": {
    "input": [{"name": "turn", "type": "record", "from": "source", "required": True}],
    "output": [{"name": "memo", "type": "text", "required": True}]}}

DEMO_STAGES = [
    {"name": "pre", "kind": "hook", "run": "scripts/pre", "with": {}, "stop_if": "not pre.keep"},
    {"name": "gate", "kind": "llm", "engine": "claude:haiku", "prompt": "gate.md", "form": GATE_FORM,
     "stop_if": "gate.verdict == 'drop'"},
    {"name": "main", "kind": "agent", "engine": "claude:sonnet", "prompt": "SKILL.md", "form": MAIN_FORM,
     "when": "gate.verdict == 'keep'"},
]

PROBE_PARAMS = {
    "count": {"type": "int", "required": True, "default": None},
    "label": {"type": "str", "required": False, "default": "x"},
    "tags": {"type": "list", "required": False, "default": []},
    "flag": {"type": "bool", "required": False, "default": False},
    "ratio": {"type": "float", "required": False, "default": 0.5},
}


def module(name):
    """Import ``name``; a missing module is reported as an assertion failure."""
    assert importlib.util.find_spec(name) is not None, f"{name} does not exist yet"
    return importlib.import_module(name)


def unique(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def write_demo(home, edit=None, *, scripts=True):
    """The demo skill in the declared shape under ``home/pipelines/demo/``. ``edit(stages, d)`` may
    change the stage list or the files before pipeline.yaml is written."""
    d = home / "pipelines" / "demo"
    (d / "scripts").mkdir(parents=True, exist_ok=True)
    (d / "gate.md").write_text(GATE_TEXT, encoding="utf-8")
    (d / "SKILL.md").write_text(MAIN_TEXT, encoding="utf-8")
    if scripts:
        (d / "scripts" / "pre").write_text(SCRIPT_TEXT, encoding="utf-8")
    stages = copy.deepcopy(DEMO_STAGES)
    if edit is not None:
        edit(stages, d)
    cfg = {
        "name": "demo",
        "source": {"kind": "board"},
        "trigger": {"debounce": "5s", "cooldown": "3m", "sweep": "10m"},
        "ordered": True,
        "stages": stages,
        "sink": {"kind": "jsonl"},
    }
    (d / "pipeline.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return d


@pytest.fixture
def home(tmp_path):
    return tmp_path / "home"


@pytest.fixture
def probe():
    """A builtin with every parameter type; a fresh name per test so the registry never collides."""
    builtins = module("blast.pipeline.builtins")
    name = unique("probe")

    @builtins.builtin(name, params=PROBE_PARAMS)
    def fn(data, env):
        return {"ok": True}

    return name


# -- criterion 1 and 2: conditions ---------------------------------------------------------------

TRUTH = [
    ("gate.verdict == 'drop'", {"gate": {"verdict": "drop"}}, True),
    ("gate.verdict == 'drop'", {"gate": {"verdict": "keep"}}, False),
    ("not pre.keep", {"pre": {"keep": False}}, True),
    ("not pre.keep", {"pre": {"keep": True}}, False),
    ("pre.keep == true", {"pre": {"keep": True}}, True),
    ("pre.keep == false", {"pre": {"keep": True}}, False),
    ("gate.n == 2.0", {"gate": {"n": 2}}, True),
    ("gate.n != 2", {"gate": {"n": 2}}, False),
    ("gate.n < 3", {"gate": {"n": 2}}, True),
    ("gate.n <= 2", {"gate": {"n": 2}}, True),
    ("gate.n > 2", {"gate": {"n": 2}}, False),
    ("gate.n >= 2", {"gate": {"n": 2}}, True),
    ("main.result.count == 3", {"main": {"result": {"count": 3}}}, True),
    # a stage that was skipped, or a missing key, reads as null
    ("gate.verdict == 'keep'", {}, False),
    ("gate.verdict == null", {}, True),
    ("gate.verdict == null", {"gate": {}}, True),
    ("main.result.count == null", {"main": {}}, True),
    ("gate.verdict != null", {"gate": {"verdict": "keep"}}, True),
    # in: a name on the right, and a list literal on the right
    ("'keep' in pre.tags", {"pre": {"tags": ["keep", "x"]}}, True),
    ("gate.verdict in ['keep', 'drop']", {"gate": {"verdict": "drop"}}, True),
    ("gate.verdict in ['keep']", {"gate": {"verdict": "drop"}}, False),
    ("gate.verdict in ['keep']", {}, False),
    # and / or / not with parentheses; `and` binds tighter than `or`
    ("gate.verdict == 'keep' and not pre.skip", {"gate": {"verdict": "keep"}, "pre": {"skip": False}}, True),
    ("gate.verdict == 'drop' or pre.keep", {"gate": {"verdict": "keep"}, "pre": {"keep": True}}, True),
    ("(gate.verdict == 'drop' or pre.keep) and main.x == 1",
     {"gate": {"verdict": "keep"}, "pre": {"keep": True}, "main": {"x": 1}}, True),
    ("not (gate.verdict == 'keep' and pre.keep)",
     {"gate": {"verdict": "keep"}, "pre": {"keep": True}}, False),
    ("gate.verdict == 'drop' or gate.verdict == 'keep' and pre.keep",
     {"gate": {"verdict": "keep"}, "pre": {"keep": False}}, False),
]


@pytest.mark.parametrize("text, values, expected", TRUTH, ids=[t[0] for t in TRUTH])
def test_condition_evaluates_with_missing_values_as_null(text, values, expected):
    conditions = module("blast.pipeline.conditions")

    result = conditions.parse_condition(text, NAMES).evaluate(values)

    assert result is expected, f"{text!r} with {values!r}"


REJECTED = [
    ("len(gate.reason) > 0", "call"),
    ("gate.tags[0] == 'x'", "subscript"),
    ("(lambda: 1)() == 1", "lambda"),
    ("gate.tags == [x for x in gate.tags]", "comprehension"),
    ("gate.n + 1 == 2", "arithmetic"),
    ("gate.n * 2 == 4", "arithmetic"),
    ("1 + 1 == 2", "arithmetic on constants"),
    ("f'{gate.verdict}' == 'keep'", "f-string"),
    ("gate._secret == 1", "underscore in a path"),
    ("gate.__class__ == 1", "dunder in a path"),
    ("gate.__dict__ == 1", "dunder in a path"),
    ("_gate.verdict == 'x'", "underscore root name"),
    ("__import__('os') == 1", "call and underscore name"),
    ("ghost.verdict == 'x'", "name not in names"),
    ("gate.verdict == 'keep' and ghost == 1", "name not in names, second operand"),
    ("gate.verdict ==", "syntax error"),
    ("gate.verdict == 'keep'))", "syntax error"),
]


@pytest.mark.parametrize("text, kind", REJECTED, ids=[f"{k}: {t}" for t, k in REJECTED])
def test_condition_outside_the_grammar_is_refused_at_parse_time(text, kind):
    conditions = module("blast.pipeline.conditions")

    with pytest.raises(ValueError):
        conditions.parse_condition(text, NAMES)


# -- criterion 5: builtin registry ---------------------------------------------------------------

HOOK_ENV_FIELDS = ("home", "pipeline", "stream", "unit_id", "clock")


def make_env(home):
    builtins = module("blast.pipeline.builtins")
    return builtins.HookEnv(home=home, pipeline="demo", stream="board", unit_id="u1", clock=lambda: 0.0)


def test_builtin_is_called_with_data_and_env(home):
    builtins = module("blast.pipeline.builtins")
    name = unique("echo")

    @builtins.builtin(name, params={})
    def echo(data, env):
        return {"x": data["x"], "unit": env.unit_id}

    assert builtins.get_builtin(name)({"x": 1}, make_env(home)) == {"x": 1, "unit": "u1"}


def test_registering_the_same_builtin_name_twice_raises():
    builtins = module("blast.pipeline.builtins")
    name = unique("twice")
    builtins.builtin(name, params={})(lambda data, env: {})

    with pytest.raises(Exception):  # the exception type is not specified; any error counts
        builtins.builtin(name, params={})(lambda data, env: {})


def test_hook_env_has_the_declared_fields(home):
    builtins = module("blast.pipeline.builtins")

    assert tuple(f.name for f in dataclasses.fields(builtins.HookEnv)) == HOOK_ENV_FIELDS


@pytest.mark.parametrize("field", HOOK_ENV_FIELDS)
def test_hook_env_field_cannot_be_assigned(home, field):
    env = make_env(home)

    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(env, field, "changed")


# -- criterion 3: the demo skill loads -----------------------------------------------------------

def test_demo_skill_loads_with_three_stages_in_order(home):
    from blast.pipeline.skill import load_skill

    write_demo(home)
    skill = load_skill("demo", home=home)

    assert isinstance(skill.stages, tuple)
    assert [(s.name, s.kind) for s in skill.stages] == [("pre", "hook"), ("gate", "llm"), ("main", "agent")]


def test_demo_stage_conditions_are_kept_as_declared(home):
    from blast.pipeline.skill import load_skill

    write_demo(home)
    pre, gate, main = load_skill("demo", home=home).stages

    assert pre.stop_if == "not pre.keep"
    assert gate.stop_if == "gate.verdict == 'drop'"
    assert main.when == "gate.verdict == 'keep'"
    assert (pre.when, gate.when, main.stop_if) == (None, None, None)


# -- criterion 4: SkillError naming the culprit (no builtins) -----------------------------------

def _link_outside(stages, d):
    """Replace scripts/pre with a symlink to a file outside the skill directory."""
    outside = d.parents[2] / "outside.sh"
    outside.write_text(SCRIPT_TEXT, encoding="utf-8")
    (d / "scripts" / "pre").unlink()
    (d / "scripts" / "pre").symlink_to(outside)


def _append_source_stage(stages, d):
    stages.append({"name": "source", "kind": "hook", "run": "scripts/pre", "with": {}})


STAGE_ERRORS = [
    ("unknown kind", lambda s, d: s[1].update(kind="bogus"), "bogus"),
    ("duplicate stage name", lambda s, d: s[2].update(name="gate"), "gate"),
    ("stage named source", _append_source_stage, "source"),
    ("unknown stage key", lambda s, d: s[1].update(retries=3), "retries"),
    ("engine on a hook", lambda s, d: s[0].update(engine="claude:haiku"), "engine"),
    ("agent engine is openai", lambda s, d: s[2].update(engine="openai:gpt-4o"), "openai:gpt-4o"),
    ("agent engine is codex", lambda s, d: s[2].update(engine="codex:o3"), "codex:o3"),
    ("agent engine has no model", lambda s, d: s[2].update(engine="claude"), "claude"),
    ("agent engine has an empty model", lambda s, d: s[2].update(engine="claude:"), "claude:"),
    ("when names its own stage", lambda s, d: s[2].update(when="main.verdict == 'keep'"), "main"),
    ("when names a later stage", lambda s, d: s[1].update(when="main.verdict == 'keep'"), "main"),
    ("stop_if names a later stage", lambda s, d: s[0].update(stop_if="gate.verdict == 'drop'"), "gate"),
    ("missing prompt file", lambda s, d: (d / "gate.md").unlink(), "gate.md"),
    ("missing script", lambda s, d: (d / "scripts" / "pre").unlink(), "pre"),
    ("script path with ..", lambda s, d: s[0].update(run="scripts/../../escape"), ".."),
    ("script symlink leaves the skill directory", _link_outside, "pre"),
]


def assert_demo_loads(home):
    """Control: the unmodified demo loads, so a row below fails on its own edit, not on the shape."""
    from blast.pipeline.skill import load_skill

    skill = load_skill("demo", home=home)
    assert [s.name for s in skill.stages] == ["pre", "gate", "main"]


@pytest.mark.parametrize("label, edit, culprit", STAGE_ERRORS, ids=[r[0] for r in STAGE_ERRORS])
def test_bad_stage_declaration_is_refused_and_names_the_culprit(home, label, edit, culprit):
    from blast.pipeline.skill import SkillError, load_skill

    write_demo(home)
    assert_demo_loads(home)
    write_demo(home, edit, scripts=True)

    with pytest.raises(SkillError, match=re.escape(culprit)):
        load_skill("demo", home=home)


# -- criterion 4: SkillError for with: parameters (needs a registered builtin) ------------------

WITH_ERRORS = [
    ("unknown builtin", "builtin:no_such_builtin", {}, "no_such_builtin"),
    ("unknown with parameter", "builtin:{probe}", {"count": 1, "bogus": 2}, "bogus"),
    ("missing required parameter", "builtin:{probe}", {}, "count"),
    ("int given a string", "builtin:{probe}", {"count": "three"}, "count"),
    ("int given a bool", "builtin:{probe}", {"count": True}, "count"),
    ("int given a float", "builtin:{probe}", {"count": 1.5}, "count"),
    ("str given an int", "builtin:{probe}", {"count": 1, "label": 3}, "label"),
    ("list given a string", "builtin:{probe}", {"count": 1, "tags": "a"}, "tags"),
    ("bool given a string", "builtin:{probe}", {"count": 1, "flag": "yes"}, "flag"),
    ("float given a string", "builtin:{probe}", {"count": 1, "ratio": "half"}, "ratio"),
]


@pytest.mark.parametrize("label, run, with_, culprit", WITH_ERRORS, ids=[r[0] for r in WITH_ERRORS])
def test_bad_hook_with_is_refused_and_names_the_culprit(home, probe, label, run, with_, culprit):
    from blast.pipeline.skill import SkillError, load_skill

    def hook(run_, with_values):
        def edit(stages, d):
            stages[0] = {"name": "pre", "kind": "hook", "run": run_, "with": with_values,
                         "stop_if": "not pre.keep"}
        return edit

    write_demo(home, hook(f"builtin:{probe}", {"count": 2}), scripts=False)
    assert_demo_loads(home)
    write_demo(home, hook(run.format(probe=probe), with_), scripts=False)

    with pytest.raises(SkillError, match=re.escape(culprit)):
        load_skill("demo", home=home)


WITH_OK = [
    {"count": 2},
    {"count": 2, "label": "y", "tags": ["a"], "flag": True, "ratio": 0.25},
]


@pytest.mark.parametrize("with_", WITH_OK, ids=["required only", "every parameter"])
def test_valid_hook_with_loads(home, probe, with_):
    from blast.pipeline.skill import load_skill

    def edit(stages, d):
        stages[0] = {"name": "pre", "kind": "hook", "run": f"builtin:{probe}", "with": with_,
                     "stop_if": "not pre.keep"}

    write_demo(home, edit, scripts=False)

    assert [s.name for s in load_skill("demo", home=home).stages] == ["pre", "gate", "main"]


# -- criterion 6: .py files in the skill directory are never imported ---------------------------

@pytest.mark.parametrize("where", [(), ("builtins",)], ids=["skill root", "builtins directory"])
def test_python_file_in_the_skill_directory_is_not_imported_by_loading(tmp_path, home, where):
    from blast.pipeline.skill import load_skill

    d = write_demo(home)
    target = d.joinpath(*where)
    target.mkdir(parents=True, exist_ok=True)
    marker = tmp_path / ("marker-" + ("-".join(where) or "root"))
    (target / "planted.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('imported')\n", encoding="utf-8")

    skill = load_skill("demo", home=home)

    assert [s.name for s in skill.stages] == ["pre", "gate", "main"]
    assert not marker.exists(), "a .py file in the skill directory was imported"


# -- criterion 7: the digest follows the files a stage refers to --------------------------------

@pytest.mark.parametrize("changed", ["gate.md", "SKILL.md", "scripts/pre"])
def test_digest_changes_when_a_referenced_file_changes(home, changed):
    from blast.pipeline.skill import load_skill

    d = write_demo(home)
    first = load_skill("demo", home=home).digest
    assert load_skill("demo", home=home).digest == first, "the same files give the same digest"

    path = d / changed
    path.write_text(path.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")

    assert load_skill("demo", home=home).digest != first, f"digest did not change for {changed}"


# -- criterion 8: the built-in ltm skill exposes its stages -------------------------------------

def test_builtin_ltm_skill_exposes_gate_related_writer_in_order(tmp_path):
    from blast.pipeline.skill import load_skill

    skill = load_skill("ltm", home=tmp_path)

    assert [s.name for s in skill.stages] == ["gate", "related", "writer"]
