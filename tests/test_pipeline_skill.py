"""Pipeline skills: the PipelineForm a skill declares, how a skill directory loads, and how a run
reacts to a skill that is missing, changed or broken.

Form and skill tests call the new modules directly; they import them inside each test, so a missing
module fails only the tests that need it. Run tests drive ``Pipeline`` on a local bus with scripted
engines (FunctionEngine), as test_pipeline_ledger.py does.
"""
import copy
import hashlib
import json
import os
import re
import time
from pathlib import Path

import pytest
import yaml

from blast import BlastEngine
from blast.bus import LocalBus
from blast.cli import main
from blast.pipeline import EngineError, FunctionEngine, Gate, MemorySink, Pipeline, Writer, build_pipeline
from fakes import FakeEmbedder, bound_engine

PROJECT = "test"
CATEGORIES = ["constraint", "decision", "postmortem", "observation"]

# sha256 of the current prompt files (blast/pipelines/ltm/gate.md and SKILL.md).
GATE_SHA = "726095d4662b60b04c53384eceeee59d56bf00654b992829190d2ef1baed0de7"
WRITER_SHA = "324196432e7ee96ef50703c03aab72fcc2d55818c267045d92de3d724c86143c"

GATE_TEXT = "gate prompt for the test skill"
MAIN_TEXT = "writer prompt for the test skill"
INPUTS = {"turn": {"turn_id": "t1"}, "related": [{"id": "m1", "summary": "old"}, {"id": "m2", "summary": "older"}]}


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# -- the form a skill declares -------------------------------------------------------------------

def form_dict(*, max_items=3, list_on_invalid="drop", category_on_invalid="drop"):
    """The ltm form (design §3.1). ``None`` leaves ``on_invalid`` unset, which means ``retry``."""
    category = {"name": "category", "type": "choice", "options": CATEGORIES, "default": "observation"}
    if category_on_invalid:
        category["on_invalid"] = category_on_invalid
    memories = {"name": "memories", "type": ["record"], "max_items": max_items, "fields": [
        {"name": "summary", "type": "text", "required": True},
        category,
        {"name": "tags", "type": ["text"]},
        {"name": "supersedes", "type": ["ref"], "one_of": "related.id", "on_invalid": "drop"},
    ]}
    if list_on_invalid:
        memories["on_invalid"] = list_on_invalid
    return {"schema_version": 2, "fields": {
        "input": [{"name": "turn", "type": "record", "from": "source", "required": True},
                  {"name": "related", "type": ["record"], "from": "builtin:related_memories"}],
        "output": [memories],
    }}


# -- skill directories ---------------------------------------------------------------------------

def base_config():
    return {
        "name": "ltm",
        "source": {"kind": "bus", "channel": "extract"},
        "ordered": False,
        "engine": {"gate": "claude:haiku", "main": "claude:sonnet"},
        "retry": {"max_attempts": 3, "backoff": ["30s", "30m"]},
        "hooks": {"prefilter": "builtin:turn_filter"},
        "form": form_dict(),
        "sink": {"kind": "memory"},
    }


def write_skill(root, *, gate=GATE_TEXT, main=MAIN_TEXT, config=None, name="ltm"):
    """A complete skill directory under ``root/pipelines/<name>/``."""
    d = Path(root) / "pipelines" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "gate.md").write_text(gate, encoding="utf-8")
    (d / "SKILL.md").write_text(main, encoding="utf-8")
    cfg = base_config() if config is None else config
    (d / "pipeline.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return d


# -- form ----------------------------------------------------------------------------------------

GOOD = {"memories": [{"summary": "Redis runs on 6380", "category": "constraint", "tags": ["redis"],
                      "supersedes": ["m1"]}]}


def test_valid_output_passes_unchanged():
    from blast.pipeline.form import PipelineForm

    values, warnings = PipelineForm.from_dict(form_dict()).check_output(copy.deepcopy(GOOD), INPUTS)

    assert values == GOOD and warnings == []


def test_empty_list_is_a_valid_answer():
    from blast.pipeline.form import PipelineForm

    values, warnings = PipelineForm.from_dict(form_dict()).check_output({"memories": []}, INPUTS)

    assert values == {"memories": []} and warnings == []


def test_one_of_bad_id_is_removed_and_the_memory_kept_with_a_warning():
    from blast.pipeline.form import PipelineForm

    data = {"memories": [{"summary": "S", "category": "decision", "supersedes": ["m1", "ghost"]}]}
    values, warnings = PipelineForm.from_dict(form_dict()).check_output(data, INPUTS)

    assert len(values["memories"]) == 1
    assert values["memories"][0]["summary"] == "S"
    assert values["memories"][0]["supersedes"] == ["m1"]
    assert warnings


@pytest.mark.parametrize("bad", [
    {"category": "decision"},                # the required summary is missing
    {"summary": "   "},                      # blank counts as missing
])
def test_bad_required_field_drops_that_record_when_the_list_says_drop(bad):
    from blast.pipeline.form import PipelineForm

    data = {"memories": [{"summary": "Keep"}, bad]}
    values, warnings = PipelineForm.from_dict(form_dict(list_on_invalid="drop")).check_output(data, INPUTS)

    assert [m["summary"] for m in values["memories"]] == ["Keep"]
    assert warnings


@pytest.mark.parametrize("bad", [{"category": "decision"}, {"summary": ""}])
def test_bad_required_field_with_default_retry_raises(bad):
    from blast.pipeline.form import FormError, PipelineForm

    data = {"memories": [{"summary": "Keep"}, bad]}
    with pytest.raises(FormError):
        PipelineForm.from_dict(form_dict(list_on_invalid=None)).check_output(data, INPUTS)


def test_optional_field_marked_drop_falls_back_to_its_default():
    from blast.pipeline.form import PipelineForm

    data = {"memories": [{"summary": "S", "category": "bogus"}]}
    values, warnings = PipelineForm.from_dict(form_dict()).check_output(data, INPUTS)

    assert values["memories"][0]["summary"] == "S"
    assert values["memories"][0]["category"] == "observation"
    assert warnings


def test_max_items_drops_bad_items_first_and_truncates_after():
    from blast.pipeline.form import PipelineForm

    data = {"memories": [{"category": "x"}, {"summary": "a"}, {"summary": "b"}, {"summary": "c"}]}
    values, warnings = PipelineForm.from_dict(form_dict(max_items=2)).check_output(data, INPUTS)

    assert [m["summary"] for m in values["memories"]] == ["a", "b"]
    assert warnings


@pytest.mark.parametrize("data", [
    {"memories": [{"category": "x"}]},
    {"memories": [{"category": "x"}, {"summary": ""}]},
])
def test_non_empty_list_with_every_item_dropped_raises(data):
    from blast.pipeline.form import FormError, PipelineForm

    with pytest.raises(FormError):
        PipelineForm.from_dict(form_dict()).check_output(data, INPUTS)


def test_form_error_is_a_value_error():
    from blast.pipeline.form import FormError

    assert issubclass(FormError, ValueError)


def test_bad_value_without_on_invalid_raises_by_default():
    from blast.pipeline.form import FormError, PipelineForm

    form = PipelineForm.from_dict(form_dict(list_on_invalid=None, category_on_invalid=None))
    with pytest.raises(FormError):
        form.check_output({"memories": [{"summary": "S", "category": "bogus"}]}, INPUTS)


def _with_field(**extra):
    d = form_dict()
    d["fields"]["output"][0]["fields"][1].update(extra)  # the category field
    return d


def _with_list(**extra):
    d = form_dict()
    d["fields"]["output"][0].update(extra)
    return d


def _nested_record():
    d = form_dict()
    d["fields"]["output"][0]["fields"].append(
        {"name": "detail", "type": "record", "fields": [{"name": "note", "type": "text"}]})
    return d


@pytest.mark.parametrize("make_decl", [
    lambda: _with_field(role="worker"),
    lambda: _with_field(display="card"),
    lambda: _with_field(colour="red"),
    lambda: _with_list(halt_on="bad"),
    lambda: _with_list(role="worker"),
    _nested_record,
], ids=["role-on-field", "display-on-field", "unknown-attribute", "halt_on-on-list", "role-on-list",
        "record-nested-two-levels"])
def test_work_item_only_or_unknown_declarations_are_refused(make_decl):
    from blast.pipeline.form import PipelineForm

    with pytest.raises(ValueError):
        PipelineForm.from_dict(make_decl())


# -- skill loading -------------------------------------------------------------------------------

def test_builtin_ltm_loads_with_the_empty_home(tmp_path):
    from blast.pipeline.skill import load_skill

    skill = load_skill("ltm", home=tmp_path)

    assert skill.path.name == "ltm"
    assert skill.config["name"] == "ltm"
    assert skill.form is not None


def test_builtin_ltm_prompts_are_the_current_prompt_files(tmp_path):
    from blast.pipeline.skill import load_skill

    skill = load_skill("ltm", home=tmp_path)

    assert sha(skill.gate_prompt) == GATE_SHA
    assert sha(skill.main_prompt) == WRITER_SHA


def test_pipelines_in_the_working_directory_are_not_loaded(tmp_path, monkeypatch):
    from blast.pipeline.skill import load_skill

    repo = tmp_path / "repo"
    write_skill(repo, gate="planted gate", main="planted writer")
    monkeypatch.chdir(repo)

    skill = load_skill("ltm", home=tmp_path / "empty-home")

    assert sha(skill.gate_prompt) == GATE_SHA
    assert sha(skill.main_prompt) == WRITER_SHA


def test_blast_home_directory_replaces_the_builtin_one(tmp_path, monkeypatch):
    from blast.pipeline.skill import load_skill

    home = tmp_path / "home"
    write_skill(home, gate="custom gate", main="custom writer")
    monkeypatch.setenv("BLAST_HOME", str(home))

    skill = load_skill("ltm")

    assert skill.gate_prompt == "custom gate"
    assert skill.main_prompt == "custom writer"


@pytest.mark.parametrize("missing", ["gate.md", "SKILL.md", "pipeline.yaml"])
def test_override_directory_with_a_missing_file_raises_and_is_not_filled_from_builtin(tmp_path, missing):
    from blast.pipeline.skill import SkillError, load_skill

    d = write_skill(tmp_path)
    (d / missing).unlink()

    with pytest.raises(SkillError):
        load_skill("ltm", home=tmp_path)


@pytest.mark.parametrize("changed", ["gate.md", "SKILL.md", "pipeline.yaml"])
def test_digest_changes_when_any_skill_file_changes(tmp_path, changed):
    from blast.pipeline.skill import load_skill

    d = write_skill(tmp_path)
    first = load_skill("ltm", home=tmp_path).digest
    assert load_skill("ltm", home=tmp_path).digest == first, "the same files give the same digest"

    with open(d / changed, "a", encoding="utf-8") as f:
        f.write("\n# edited\n")

    assert load_skill("ltm", home=tmp_path).digest != first


@pytest.mark.parametrize("edit, word", [
    (lambda c: c.update(colour="red"), "colour"),
    (lambda c: c.update(source={"kind": "board"}), "board"),
    (lambda c: c["hooks"].update(prefilter="scripts/prefilter"), "scripts"),
    (lambda c: c["form"]["fields"]["input"][1].update({"from": "scripts/diff"}), "scripts"),
    (lambda c: c.update(trigger={"debounce": "5s"}), "trigger"),
], ids=["unknown-key", "source-board", "scripts-hook", "scripts-input-source", "trigger"])
def test_unknown_or_unsupported_config_is_refused_and_named(tmp_path, edit, word):
    from blast.pipeline.skill import SkillError, load_skill

    cfg = base_config()
    edit(cfg)
    write_skill(tmp_path, config=cfg)

    with pytest.raises(SkillError, match=re.escape(word)):
        load_skill("ltm", home=tmp_path)


# -- running through Pipeline --------------------------------------------------------------------

class Clock:
    """Injected as ``clock=``; backoff is advanced by hand."""

    def __init__(self):
        self.t = time.time() + 60

    def __call__(self):
        return self.t

    def advance(self, secs):
        self.t += secs


class FailOnce(MemorySink):
    """The first write fails, as a sink that is not ready does."""

    def __init__(self, home):
        super().__init__(home, embedder=FakeEmbedder())
        self.fails = 1

    def write(self, turn, memories, verdict=None, ref=None):
        if self.fails:
            self.fails -= 1
            raise RuntimeError("sink is not ready")
        return super().write(turn, memories, verdict, ref=ref)


@pytest.fixture
def home(tmp_path):
    bound_engine(tmp_path, FakeEmbedder())  # registers project "test"
    return tmp_path


def turn(tid):
    user = f"Remember: fact {tid} is worth keeping. Redis runs on port 6380 in this repo."
    return {"turn_id": tid, "session_id": "s1", "project": PROJECT, "agent": "claude", "cwd": "/w",
            "extractor": "textstream", "user": user, "transcript": f"USER: {user}\nASSISTANT: Noted.",
            "tools": {}, "tool_errors": 0, "incomplete": False}


def tid_of(prompt):
    m = re.search(r"fact (\S+) is worth", prompt or "")
    return m.group(1) if m else None


def model(name, answer):
    return FunctionEngine(lambda system, prompt: answer(tid_of(prompt), prompt), name=name)


def keep_all(tid, prompt):
    return '{"keep": true, "reason": "user rule"}'


def good_memory(tid, prompt):
    return json.dumps({"memories": [{"summary": f"Fact {tid} is worth keeping, recorded in full."}]})


def calls(engine, tid=None):
    return [c for c in engine.calls if tid is None or tid_of(c["prompt"]) == tid]


def memory_ids(home):
    path = home / "events.jsonl"
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    return [r["id"] for r in rows if r.get("type") == "MEMORY"]


def expected_ids(tids):
    return sorted(BlastEngine.deterministic_learning_id(f"pipeline:{t}", 0) for t in tids)


def results(home):
    """Every unit's saved result, whatever the ledger's file layout."""
    root = home / "pipelines-state"
    if not root.exists():
        return []
    return [json.loads(p.read_text(encoding="utf-8")) for p in root.rglob("*result*.json")]


def make(home, bus, gate, writer, *, sink=None, clock=None):
    """A pipeline whose stages take their system prompts from the skill (no ``system=`` given)."""
    kw = {"clock": clock} if clock is not None else {}
    return Pipeline(bus, Gate(gate), Writer(writer), sink or MemorySink(home, embedder=FakeEmbedder()),
                    home=home, **kw)


def states(pipe):
    return pipe.summary()["states"]


def test_default_config_sends_the_skill_prompts_to_both_engines(home):
    bus = LocalBus(home)
    bus.publish("extract", "turn.extracted", turn("x_1"))
    gate, writer = model("gate", keep_all), model("writer", good_memory)

    pipe = make(home, bus, gate, writer)
    pipe.run(since=0, timeout=0.3)

    assert calls(gate) and calls(writer)
    assert all(sha(c["system"]) == GATE_SHA for c in gate.calls)
    assert all(sha(c["system"]) == WRITER_SHA for c in writer.calls)
    assert states(pipe)["done"] == 1


def test_explicit_system_prompts_win_over_the_skill(home):
    bus = LocalBus(home)
    bus.publish("extract", "turn.extracted", turn("x_1"))
    gate, writer = model("gate", keep_all), model("writer", good_memory)
    pipe = Pipeline(bus, Gate(gate, system="explicit gate"), Writer(writer, system="explicit writer"),
                    MemorySink(home, embedder=FakeEmbedder()), home=home)

    pipe.run(since=0, timeout=0.3)

    assert gate.calls[0]["system"] == "explicit gate"
    assert writer.calls[0]["system"] == "explicit writer"


def test_writer_answer_with_every_memory_invalid_waits_and_goes_dead_after_three_attempts(home):
    bus = LocalBus(home)
    bus.publish("extract", "turn.extracted", turn("x_1"))
    clock = Clock()
    gate = model("gate", keep_all)
    writer = model("writer", lambda tid, p: '{"memories": [{"category": "decision"}]}')
    pipe = make(home, bus, gate, writer, clock=clock)

    pipe.run(since=0, timeout=0.3)
    for _ in range(2):
        clock.advance(2000)
        pipe.run(timeout=0.3)

    assert states(pipe)["dead"] == 1
    assert len(calls(writer, "x_1")) == 3
    assert memory_ids(home) == []


def test_partly_invalid_memories_write_the_valid_one_and_record_a_warning(home):
    bus = LocalBus(home)
    bus.publish("extract", "turn.extracted", turn("x_1"))
    writer = model("writer", lambda tid, p: json.dumps({"memories": [
        {"summary": f"Fact {tid} is worth keeping, recorded in full."}, {"category": "decision"}]}))

    pipe = make(home, bus, model("gate", keep_all), writer)
    pipe.run(since=0, timeout=0.3)

    assert sorted(memory_ids(home)) == expected_ids(["x_1"])
    assert states(pipe)["done"] == 1
    assert any(r.get("warnings") for r in results(home))


def test_skill_broken_during_a_run_raises_and_counts_no_attempt_and_moves_no_watermark(home):
    from blast.pipeline.skill import SkillError

    bus = LocalBus(home)
    write_skill(home)
    bus.publish("extract", "turn.extracted", turn("x_1"))
    gate, writer = model("gate", keep_all), model("writer", good_memory)
    first = make(home, bus, gate, writer)
    first.run(since=0, timeout=0.3)
    watermark = first.cursor.load()

    bus.publish("extract", "turn.extracted", turn("x_2"))
    broken = home / "pipelines" / "ltm" / "pipeline.yaml"
    broken.write_text("colour: red\n", encoding="utf-8")
    for _ in range(4):  # more tries than max_attempts: none may count
        with pytest.raises(SkillError):
            make(home, bus, gate, writer).run(timeout=0.3)
    assert make(home, bus, gate, writer).cursor.load() == watermark
    assert len(calls(writer, "x_2")) == 0

    write_skill(home)  # repaired
    fixed = make(home, bus, gate, writer)
    fixed.run(timeout=0.3)

    assert states(fixed)["done"] == 2 and states(fixed)["dead"] == 0
    assert len(calls(writer, "x_2")) == 1


def test_changed_form_replays_saved_outputs_without_asking_again(home):
    bus = LocalBus(home)
    write_skill(home)
    bus.publish("extract", "turn.extracted", turn("x_1"))
    clock = Clock()
    gate, writer = model("gate", keep_all), model("writer", good_memory)

    first = make(home, bus, gate, writer, sink=FailOnce(home), clock=clock)
    first.run(since=0, timeout=0.3)
    clock.advance(2000)
    assert len(calls(writer, "x_1")) == 1 and memory_ids(home) == []

    cfg = base_config()
    cfg["form"]["fields"]["output"][0]["max_items"] = 1
    write_skill(home, config=cfg)
    second = make(home, bus, gate, writer, clock=clock)
    second.run(timeout=0.3)

    assert len(calls(gate, "x_1")) == 1 and len(calls(writer, "x_1")) == 1, "outputs were valid: only the write"
    assert sorted(memory_ids(home)) == expected_ids(["x_1"])


def test_learn_status_still_works_with_a_broken_skill(home, capsys):
    bus = LocalBus(home)
    write_skill(home)
    bus.publish("extract", "turn.extracted", turn("x_1"))
    make(home, bus, model("gate", keep_all), model("writer", good_memory)).run(since=0, timeout=0.3)
    (home / "pipelines" / "ltm" / "pipeline.yaml").write_text("colour: red\n", encoding="utf-8")

    assert main(["--home", str(home), "learn", "status", "--json"]) == 0

    out = json.loads(capsys.readouterr().out)
    assert out["states"]["done"] == 1


# -- build_pipeline engines ----------------------------------------------------------------------

def test_build_pipeline_takes_engines_from_pipeline_yaml_when_none_are_given(home):
    cfg = base_config()
    cfg["engine"] = {"gate": "claude:tiny-gate", "main": "claude:tiny-main"}
    write_skill(home, config=cfg)

    pipe = build_pipeline(home, bus=LocalBus(home))

    assert pipe.gate.engine.name == "claude:tiny-gate"
    assert pipe.writer.engine.name == "claude:tiny-main"


def test_build_pipeline_explicit_engine_wins_over_pipeline_yaml(home):
    cfg = base_config()
    cfg["engine"] = {"gate": "claude:tiny-gate", "main": "claude:tiny-main"}
    write_skill(home, config=cfg)
    gate = model("gate", keep_all)

    pipe = build_pipeline(home, bus=LocalBus(home), gate=gate)

    assert pipe.gate.engine is gate
    assert pipe.writer.engine.name == "claude:tiny-main"


# -- inputs: lead and explorer, each with its own prompts -------------------------------------------

INPUT_NAMES = ("lead", "explorer")


def write_input(skill_dir, name, *, gate="input gate", main="input writer", files=("gate.md", "SKILL.md")):
    """inputs/<name>/ of a skill directory, with the files named in ``files``."""
    folder = Path(skill_dir) / "inputs" / name
    folder.mkdir(parents=True, exist_ok=True)
    texts = {"gate.md": gate, "SKILL.md": main}
    for f in files:
        (folder / f).write_text(texts[f], encoding="utf-8")
    return folder


def test_builtin_ltm_lists_both_inputs_and_both_are_off(tmp_path):
    from blast.pipeline.skill import load_skill

    inputs = load_skill("ltm", home=tmp_path).config["inputs"]

    assert set(inputs) == set(INPUT_NAMES)
    for name in INPUT_NAMES:
        assert inputs[name]["enabled"] is False, name
        assert "projects" in inputs[name], name


@pytest.mark.parametrize("name", INPUT_NAMES)
def test_builtin_input_ships_its_own_gate_and_skill_prompts(name):
    from blast.pipeline.skill import BUILTIN_DIR

    folder = BUILTIN_DIR / "ltm" / "inputs" / name

    assert (folder / "gate.md").is_file() and (folder / "SKILL.md").is_file()


def test_inputs_in_pipeline_yaml_are_a_known_key(tmp_path):
    from blast.pipeline.skill import load_skill

    cfg = base_config()
    cfg["inputs"] = {"explorer": {"enabled": False, "projects": ["blast"]}, "lead": {"enabled": False, "projects": ["blast"]}}
    d = write_skill(tmp_path, config=cfg)
    for name in INPUT_NAMES:
        write_input(d, name)

    assert load_skill("ltm", home=tmp_path).config["inputs"]["explorer"] == {"enabled": False, "projects": ["blast"]}


def test_agent_is_no_longer_an_input_and_the_error_names_the_allowed_ones(tmp_path):
    from blast.pipeline.skill import SkillError, load_skill

    cfg = base_config()
    cfg["inputs"] = {"agent": {"enabled": False, "projects": None}}
    write_skill(tmp_path, config=cfg)

    with pytest.raises(SkillError) as err:
        load_skill("ltm", home=tmp_path)

    assert "agent" in str(err.value)
    for name in INPUT_NAMES:
        assert name in str(err.value), f"the error must list {name!r}: {err.value}"


def test_an_unknown_input_name_is_refused_and_the_allowed_ones_are_listed(tmp_path):
    from blast.pipeline.skill import SkillError, load_skill

    cfg = base_config()
    cfg["inputs"] = {"reviewer": {"enabled": True, "projects": None}}
    write_skill(tmp_path, config=cfg)

    with pytest.raises(SkillError) as err:
        load_skill("ltm", home=tmp_path)

    assert "reviewer" in str(err.value)
    for name in INPUT_NAMES:
        assert name in str(err.value), f"the error must list {name!r}: {err.value}"


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("missing", ["gate.md", "SKILL.md"])
def test_a_listed_input_without_one_of_its_prompt_files_is_refused(tmp_path, enabled, missing):
    from blast.pipeline.skill import SkillError, load_skill

    cfg = base_config()
    cfg["inputs"] = {"lead": {"enabled": enabled, "projects": None}}
    d = write_skill(tmp_path, config=cfg)
    write_input(d, "lead", files=tuple(f for f in ("gate.md", "SKILL.md") if f != missing))

    with pytest.raises(SkillError, match="lead"):
        load_skill("ltm", home=tmp_path)


def test_a_listed_input_with_both_prompt_files_loads(tmp_path):
    from blast.pipeline.skill import load_skill

    cfg = base_config()
    cfg["inputs"] = {"lead": {"enabled": True, "projects": None}}
    d = write_skill(tmp_path, config=cfg)
    write_input(d, "lead")

    assert load_skill("ltm", home=tmp_path).config["inputs"]["lead"]["enabled"] is True


def test_a_broken_symlink_as_the_home_skill_is_an_error_not_the_builtin(tmp_path):
    from blast.pipeline.skill import SkillError, load_skill

    (tmp_path / "pipelines").mkdir()
    os.symlink(tmp_path / "nowhere", tmp_path / "pipelines" / "ltm")

    with pytest.raises(SkillError):
        load_skill("ltm", home=tmp_path)
