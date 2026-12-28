"""A pipeline skill directory, in one of two shapes. Both load into a ``Skill`` with ``stages``.

- General: ``pipeline.yaml`` declares ``stages`` (hook, llm, agent), each naming its own prompt or
  script in the directory.
- ltm: no ``stages``; ``pipeline.yaml``, ``gate.md`` and ``SKILL.md``, and for each input
  ``inputs/<name>/gate.md`` and ``SKILL.md``. It loads as the stages gate, related, writer.

Built in under ``data/pipelines/<name>/``; ``$BLAST_HOME/pipelines/<name>/`` replaces the whole
directory. Nothing is read from a repository or the current directory: their content is not trusted.
"""
from __future__ import annotations

import hashlib
import json
import keyword
import re
from dataclasses import dataclass, replace
from importlib.resources import files
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple, Union

import yaml

from ..memory import CATEGORIES
from ..setup.projects import default_home
from .builtins import get_builtin
from .conditions import CONSTANTS, parse_condition
from .form import PipelineForm

BUILTIN_DIR = Path(str(files("blast_data"))) / "pipelines"
FILES = ("pipeline.yaml", "gate.md", "SKILL.md")
_KEYS = ("name", "source", "ordered", "engine", "retry", "hooks", "form", "sink", "inputs")
INPUTS = ("lead", "explorer")
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)([smh])$")

# The general shape. Source and sink kinds are names only here; their implementations are elsewhere.
_GENERAL_KEYS = ("name", "source", "trigger", "ordered", "retry", "stages", "sink")
SOURCE_KINDS = {"bus": ("kind", "channel"), "board": ("kind",)}  # kind -> the keys of ``source``
SINK_KINDS = ("memory", "staging", "jsonl", "audit")
_TRIGGER_DURATIONS = ("debounce", "cooldown", "sweep")
_STAGE_KEYS = {"hook": ("run", "with"), "llm": ("engine", "prompt", "form"),
               "agent": ("engine", "prompt", "form", "cwd", "max_turns", "timeout")}
# key -> (default, ceiling): the turns and the seconds one agent run may take
AGENT_LIMITS = {"max_turns": (20, 50), "timeout": (300, 900)}
AGENT_CWD = "source.checkout"  # the checkout of an agent stage that declares no ``cwd``
_ENGINES = {"llm": ("claude", "anthropic", "openai"), "agent": ("claude",)}
_STAGE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")

GATE_FORM = PipelineForm.from_dict({"schema_version": 2, "fields": {"output": [
    {"name": "verdict", "type": "choice", "options": ["keep", "drop"], "required": True},
    {"name": "reason", "type": "text"}]}})


class SkillError(ValueError):
    """A skill directory that cannot be used as written."""


@dataclass(frozen=True)
class Stage:
    name: str
    kind: str  # hook, llm or agent
    when: Optional[str] = None  # condition over earlier stages: false skips this one
    stop_if: Optional[str] = None  # condition over this and earlier stages: true ends the unit
    run: Optional[str] = None  # hook: "builtin:<name>" or "scripts/<name>"
    args: Optional[Mapping[str, Any]] = None  # hook: ``with``
    script: Optional[Path] = None  # hook: the file of a "scripts/" run
    engine: Optional[str] = None  # llm, agent
    prompt: Optional[str] = None  # llm, agent: the prompt's text
    form: Optional[PipelineForm] = None  # llm, agent
    cwd: Optional[str] = None  # agent: the reference to the checkout it reads
    max_turns: Optional[int] = None  # agent
    timeout: Optional[float] = None  # agent: seconds


@dataclass(frozen=True)
class Skill:
    path: Path
    config: Dict[str, Any]
    form: Optional[PipelineForm]  # ltm shape only, like the two prompts
    gate_prompt: str
    main_prompt: str
    digest: str  # of the bytes of pipeline.yaml and the files it refers to
    max_attempts: int
    backoff: Tuple[float, float]  # seconds: first wait, longest wait
    inputs: Dict[str, "Prompts"]  # input name -> its own prompts
    stages: Tuple[Stage, ...]
    trigger: Mapping[str, Any]  # durations in seconds, and ``urgent``

    def prompts(self, name: Optional[str]) -> "Prompts":
        """The prompts and digest for a turn of input ``name``; the root pair for a turn of none."""
        return self.inputs.get(name) or Prompts(self.gate_prompt, self.main_prompt, self.digest)


@dataclass(frozen=True)
class Prompts:
    gate_prompt: str
    main_prompt: str
    digest: str  # of the bytes of pipeline.yaml and these two files


def _mapping(value: Any, what: str, keys: Tuple[str, ...]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise SkillError(f"{what} must be a mapping")
    unknown = sorted(str(k) for k in set(value) - set(keys))
    if unknown:
        raise SkillError(f"{what}: unsupported keys: {', '.join(unknown)} (allowed: {', '.join(keys)})")
    return value


def _only(value: Any, what: str, supported: Any) -> None:
    if value != supported:
        raise SkillError(f"{what}: {value!r} is not supported, only {supported!r}")


def _seconds(value: Any, what: str = "retry.backoff") -> float:
    m = _DURATION.match(value) if isinstance(value, str) else None
    if not m:
        raise SkillError(f"{what}: {value!r} is not a duration like 30s, 5m or 1h")
    return float(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2)]


def _check_ltm_form(form: PipelineForm) -> None:
    """The runner fills these inputs and writes these outputs; a form asking for anything else would
    be silently ignored, so it is refused."""
    sources = {f.name: f.source for f in form.inputs}
    for name, source in sources.items():
        if source not in ("source", "builtin:related_memories"):
            raise SkillError(f"input {name!r}: from {source!r} is not supported")
    _only(sources, "form inputs", {"turn": "source", "related": "builtin:related_memories"})
    memories = form.outputs[0]
    if len(form.outputs) != 1 or memories.name != "memories" or not memories.multi or memories.leaf is not None:
        raise SkillError("the output must be one list of records named memories")
    subs = {f.name: f for f in memories.fields}
    shapes = {"summary": ("text", False), "category": ("choice", False), "tags": ("text", True),
              "supersedes": ("ref", True)}
    for name, f in subs.items():
        if name not in shapes or f.leaf is None or (f.leaf.type, f.multi) != shapes[name]:
            raise SkillError(f"memories field {name!r} is not supported as declared")
    if "summary" not in subs or not subs["summary"].required:
        raise SkillError("memories needs a required summary field")
    if "category" in subs and set(subs["category"].leaf.options) - set(CATEGORIES):
        raise SkillError(f"category options must be among {', '.join(CATEGORIES)}")
    if "supersedes" in subs and subs["supersedes"].one_of != "related.id":
        raise SkillError("supersedes needs one_of: related.id, so no memory is retired blindly")


def _parse(config: Any, name: str) -> Tuple[PipelineForm, int, Tuple[float, float]]:
    cfg = _mapping(config, "pipeline.yaml", _KEYS)
    missing = sorted({"name", "source", "engine", "hooks", "form", "sink"} - set(cfg))
    if missing:
        raise SkillError(f"pipeline.yaml: missing keys: {', '.join(missing)}")
    _only(cfg["name"], "name", name)
    source = _mapping(cfg["source"], "source", ("kind", "channel"))
    _only(source.get("kind"), "source.kind", "bus")
    _only(source.get("channel"), "source.channel", "extract")
    _only(cfg.get("ordered", False), "ordered", False)
    engine = _mapping(cfg["engine"], "engine", ("gate", "main"))
    if not all(isinstance(engine.get(k), str) and engine.get(k) for k in ("gate", "main")):
        raise SkillError("engine needs gate and main, e.g. claude:haiku")
    _only(_mapping(cfg["hooks"], "hooks", ("prefilter",)).get("prefilter"), "hooks.prefilter", "builtin:turn_filter")
    _only(_mapping(cfg["sink"], "sink", ("kind",)).get("kind"), "sink.kind", "memory")
    attempts, backoff = _parse_retry(cfg)
    for kind, switch in _mapping(cfg.get("inputs", {}), "inputs", INPUTS).items():
        switch = _mapping(switch, f"inputs.{kind}", ("enabled", "projects"))
        if type(switch.get("enabled", False)) is not bool:
            raise SkillError(f"inputs.{kind}.enabled must be true or false")
        projects = switch.get("projects")
        if projects is not None and not (isinstance(projects, list) and all(isinstance(p, str) for p in projects)):
            raise SkillError(f"inputs.{kind}.projects must be a list of project ids, or null for all")
    form = PipelineForm.from_dict(cfg["form"])
    _check_ltm_form(form)
    return form, attempts, backoff


def _parse_retry(cfg: Mapping[str, Any]) -> Tuple[int, Tuple[float, float]]:
    retry = _mapping(cfg.get("retry", {}), "retry", ("max_attempts", "backoff"))
    attempts = retry.get("max_attempts", 3)
    if type(attempts) is not int or attempts < 1:
        raise SkillError("retry.max_attempts must be a positive integer")
    backoff = retry.get("backoff", ["30s", "30m"])
    if not isinstance(backoff, list) or len(backoff) != 2:
        raise SkillError("retry.backoff is [first wait, longest wait]")
    return attempts, (_seconds(backoff[0]), _seconds(backoff[1]))


def _ltm_stages(config: Mapping[str, Any], form: PipelineForm, gate: str, main: str) -> Tuple[Stage, ...]:
    """The ltm shape as stages, with the root prompts (``Skill.prompts`` has each input's own)."""
    engine = config["engine"]
    # related memories are the output of the stage before the writer
    inputs = tuple(replace(f, source="related") if f.source == "builtin:related_memories" else f
                   for f in form.inputs)
    return (Stage("gate", "llm", stop_if="gate.verdict == 'drop'", engine=engine["gate"], prompt=gate,
                  form=GATE_FORM),
            Stage("related", "hook", run="builtin:related_memories", args={}),
            Stage("writer", "llm", engine=engine["main"], prompt=main, form=replace(form, inputs=inputs)))


def _read(path: Path, relative: Any, what: str) -> bytes:
    """The bytes of a file the skill refers to, which must lie inside its directory."""
    if not isinstance(relative, str) or not relative:
        raise SkillError(f"{what} must name a file in the skill directory")
    if Path(relative).is_absolute() or ".." in Path(relative).parts:
        raise SkillError(f"{what}: {relative!r} must be a relative path without ..")
    file = (path / relative).resolve()
    if path.resolve() not in file.parents:
        raise SkillError(f"{what}: {relative!r} leaves the skill directory")
    if not file.is_file():
        raise SkillError(f"{what}: {relative!r} is not a file")
    return file.read_bytes()


def _builtin(run: str, args: Mapping[str, Any], what: str) -> None:
    try:
        get_builtin(run[len("builtin:"):]).check_with(args)
    except ValueError as e:
        raise SkillError(f"{what}: {e}") from e


def _is_reference(text: Any, earlier: Tuple[str, ...]) -> bool:
    """``source``, ``source.<key>``, ``<earlier stage>`` or ``<earlier stage>.<key>``."""
    parts = text.split(".") if isinstance(text, str) else []
    return 1 <= len(parts) <= 2 and parts[0] in ("source", *earlier) and all(p.isidentifier() for p in parts)


def _agent_limits(decl: Mapping[str, Any], what: str) -> Dict[str, Any]:
    out = {}
    for key, (default, ceiling) in AGENT_LIMITS.items():
        value = decl.get(key, default)
        kinds = (int,) if key == "max_turns" else (int, float)
        if type(value) not in kinds or not 0 < value <= ceiling:
            kind = "an integer" if key == "max_turns" else "a number of seconds"
            raise SkillError(f"{what}: {key} must be {kind} above 0 and at most {ceiling}, got {value!r}")
        out[key] = value
    return out


def _parse_stage(path: Path, decl: Any, index: int, earlier: Tuple[str, ...],
                 files: Dict[str, bytes]) -> Stage:
    """One entry of ``stages``. The files it refers to are added to ``files``."""
    if not isinstance(decl, Mapping):
        raise SkillError(f"stages[{index}] must be a mapping")
    name, kind = decl.get("name"), decl.get("kind")
    if (not isinstance(name, str) or not _STAGE_NAME.match(name) or keyword.iskeyword(name)
            or name == "source" or name in CONSTANTS):
        raise SkillError(f"stages[{index}]: {name!r} cannot be a stage name")
    what = f"stage {name!r}"
    if name in earlier:
        raise SkillError(f"{what} is declared twice")
    if not isinstance(kind, str) or kind not in _STAGE_KEYS:
        raise SkillError(f"{what}: unknown kind {kind!r} (allowed: {', '.join(_STAGE_KEYS)})")
    _mapping(decl, what, ("name", "kind", "when", "stop_if", *_STAGE_KEYS[kind]))
    for key, names in (("when", earlier), ("stop_if", (*earlier, name))):
        if decl.get(key) is not None:
            try:
                parse_condition(decl[key], ("source", *names), flat=True)
            except ValueError as e:
                raise SkillError(f"{what}: {key}: {e}") from e
    common = {"name": name, "kind": kind, "when": decl.get("when"), "stop_if": decl.get("stop_if")}

    if kind == "hook":
        run, args = decl.get("run"), decl.get("with", {})
        if not isinstance(args, Mapping) or not all(isinstance(k, str) for k in args):
            raise SkillError(f"{what}: with must be a mapping")
        try:
            json.dumps(args)
        except (TypeError, ValueError) as e:
            raise SkillError(f"{what}: with must be JSON data: {e}") from e
        if isinstance(run, str) and run.startswith("builtin:"):
            _builtin(run, args, what)
            return Stage(**common, run=run, args=args)
        if not isinstance(run, str) or not run.startswith("scripts/"):
            raise SkillError(f"{what}: run is builtin:<name> or scripts/<name>, got {run!r}")
        files[run] = _read(path, run, f"{what}: run")
        return Stage(**common, run=run, args=args, script=path / run)

    engine = decl.get("engine")
    provider, _, model = engine.partition(":") if isinstance(engine, str) else ("", "", "")
    if provider not in _ENGINES[kind] or not model.strip():
        allowed = " or ".join(f"{p}:<model>" for p in _ENGINES[kind])
        raise SkillError(f"{what}: engine {engine!r} is not supported, use {allowed}")
    prompt = decl.get("prompt")
    data = _read(path, prompt, f"{what}: prompt")
    files[prompt] = data
    try:
        form = PipelineForm.from_dict(decl.get("form"))
    except (ValueError, TypeError) as e:
        raise SkillError(f"{what}: form: {e}") from e
    for f in form.inputs:
        if not _is_reference(f.source, earlier):
            raise SkillError(f"{what}: input {f.name!r}: from {f.source!r} is not source, source.<key>, "
                             "<earlier stage> or <earlier stage>.<key>")
    if kind == "agent":
        cwd = decl.get("cwd", AGENT_CWD)
        if not _is_reference(cwd, earlier):
            raise SkillError(f"{what}: cwd {cwd!r} is not a reference like source.<key>; a path is not allowed")
        common.update(cwd=cwd, **_agent_limits(decl, what))
    return Stage(**common, engine=engine, prompt=_text(data), form=form)


def _parse_trigger(decl: Any, source_kind: str) -> Dict[str, Any]:
    if source_kind != "board":
        raise SkillError("trigger is only for source.kind: board")
    trigger = dict(_mapping(decl, "trigger", (*_TRIGGER_DURATIONS, "urgent")))
    for key in _TRIGGER_DURATIONS:
        if key in trigger:
            trigger[key] = _seconds(trigger[key], f"trigger.{key}")
    if "urgent" in trigger:
        urgent = trigger["urgent"]
        if not isinstance(urgent, str) or not urgent.startswith("builtin:"):
            raise SkillError(f"trigger.urgent: {urgent!r} is not builtin:<name>")
        _builtin(urgent, {}, "trigger.urgent")
    return trigger


def _load_general(path: Path, name: str, config: Mapping[str, Any], raw: bytes) -> Skill:
    cfg = _mapping(config, "pipeline.yaml", _GENERAL_KEYS)
    missing = sorted({"name", "source", "stages", "sink"} - set(cfg))
    if missing:
        raise SkillError(f"pipeline.yaml: missing keys: {', '.join(missing)}")
    _only(cfg["name"], "name", name)
    if name == "ltm":  # its pipeline still runs the gate and writer of the other shape
        raise SkillError("pipeline.yaml: stages is not supported for ltm")
    source = cfg["source"]
    kind = source.get("kind") if isinstance(source, Mapping) else None
    if not isinstance(kind, str) or kind not in SOURCE_KINDS:
        raise SkillError(f"source.kind: {kind!r} is not one of {', '.join(SOURCE_KINDS)}")
    _mapping(source, "source", SOURCE_KINDS[kind])
    if kind == "bus" and not (isinstance(source.get("channel"), str) and source["channel"]):
        raise SkillError("source.channel must name a bus channel")
    sink = _mapping(cfg["sink"], "sink", ("kind",)).get("kind")
    if sink not in SINK_KINDS:
        raise SkillError(f"sink.kind: {sink!r} is not one of {', '.join(SINK_KINDS)}")
    if type(cfg.get("ordered", False)) is not bool:
        raise SkillError("ordered must be true or false")
    trigger = _parse_trigger(cfg["trigger"], kind) if "trigger" in cfg else {}
    attempts, backoff = _parse_retry(cfg)
    if not isinstance(cfg["stages"], list) or not cfg["stages"]:
        raise SkillError("stages must be a non-empty list")
    files = {FILES[0]: raw}
    stages: Tuple[Stage, ...] = ()
    for index, decl in enumerate(cfg["stages"]):
        stages += (_parse_stage(path, decl, index, tuple(s.name for s in stages), files),)
    return Skill(path, config, None, "", "", _digest(tuple(files), files.values()), attempts, backoff, {},
                 stages, trigger)


def load_skill(name: str, home: Optional[Union[str, Path]] = None, *, builtin: bool = False) -> Skill:
    """The skill ``name`` as its files are now: from ``home`` (default $BLAST_HOME) if it has one,
    else the built-in. ``builtin`` skips the home. SkillError if it cannot be used."""
    path = BUILTIN_DIR / name
    if not builtin:
        custom = default_home(str(home) if home is not None else None) / "pipelines" / name
        if custom.exists() or custom.is_symlink():  # a broken link is an error, not the built-in
            path = custom
    try:
        head = (path / FILES[0]).read_bytes()
        config = yaml.safe_load(_text(head))
        if isinstance(config, Mapping) and "stages" in config:
            return _load_general(path, name, config, head)
        raw = [head, *((path / f).read_bytes() for f in FILES[1:])]
        gate, main = map(_text, raw[1:])
        form, attempts, backoff = _parse(config, name)
        inputs = {}
        for kind in INPUTS:
            files = [f"inputs/{kind}/{f}" for f in FILES[1:]]
            missing = [f for f in files if not (path / f).is_file()]
            if not missing:
                own = [(path / f).read_bytes() for f in files]
                inputs[kind] = Prompts(*map(_text, own), _digest((FILES[0], *files), (raw[0], *own)))
            elif kind in (config.get("inputs") or {}):
                raise SkillError(f"input {kind!r} is listed in pipeline.yaml but has no {', '.join(missing)}")
    except (OSError, ValueError, TypeError, yaml.YAMLError) as e:
        raise SkillError(f"pipeline skill {path}: {e}") from e
    return Skill(path, config, form, gate, main, _digest(FILES, raw), attempts, backoff, inputs,
                 _ltm_stages(config, form, gate, main), {})


def _text(data: bytes) -> str:
    return data.decode("utf-8").replace("\r\n", "\n")


def _digest(names: Tuple[str, ...], raw: Any) -> str:
    digest = hashlib.sha256()
    for filename, data in zip(names, raw):
        digest.update(f"{filename}\0{len(data)}\0".encode() + data)
    return digest.hexdigest()


__all__ = ["AGENT_CWD", "AGENT_LIMITS", "GATE_FORM", "INPUTS", "Prompts", "SINK_KINDS", "SOURCE_KINDS", "Skill", "SkillError", "Stage",
           "load_skill"]
