"""A pipeline skill directory: ``pipeline.yaml``, ``gate.md`` and ``SKILL.md``, and for each input
``inputs/<name>/gate.md`` and ``SKILL.md``.

Built in under ``blast/pipelines/<name>/``; ``$BLAST_HOME/pipelines/<name>/`` replaces the whole
directory. Nothing is read from a repository or the current directory: their content is not trusted.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple, Union

import yaml

from ..memory import CATEGORIES
from ..setup.projects import default_home
from .form import PipelineForm

BUILTIN_DIR = Path(__file__).resolve().parent.parent / "pipelines"
FILES = ("pipeline.yaml", "gate.md", "SKILL.md")
_KEYS = ("name", "source", "ordered", "engine", "retry", "hooks", "form", "sink", "inputs")
INPUTS = ("lead", "explorer")
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)([smh])$")


class SkillError(ValueError):
    """A skill directory that cannot be used as written."""


@dataclass(frozen=True)
class Skill:
    path: Path
    config: Dict[str, Any]
    form: PipelineForm
    gate_prompt: str
    main_prompt: str
    digest: str  # of the bytes of the three files
    max_attempts: int
    backoff: Tuple[float, float]  # seconds: first wait, longest wait
    inputs: Dict[str, "Prompts"]  # input name -> its own prompts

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


def _seconds(value: Any) -> float:
    m = _DURATION.match(value) if isinstance(value, str) else None
    if not m:
        raise SkillError(f"retry.backoff: {value!r} is not a duration like 30s, 5m or 1h")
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
    retry = _mapping(cfg.get("retry", {}), "retry", ("max_attempts", "backoff"))
    attempts = retry.get("max_attempts", 3)
    if type(attempts) is not int or attempts < 1:
        raise SkillError("retry.max_attempts must be a positive integer")
    backoff = retry.get("backoff", ["30s", "30m"])
    if not isinstance(backoff, list) or len(backoff) != 2:
        raise SkillError("retry.backoff is [first wait, longest wait]")
    for kind, switch in _mapping(cfg.get("inputs", {}), "inputs", INPUTS).items():
        switch = _mapping(switch, f"inputs.{kind}", ("enabled", "projects"))
        if type(switch.get("enabled", False)) is not bool:
            raise SkillError(f"inputs.{kind}.enabled must be true or false")
        projects = switch.get("projects")
        if projects is not None and not (isinstance(projects, list) and all(isinstance(p, str) for p in projects)):
            raise SkillError(f"inputs.{kind}.projects must be a list of project ids, or null for all")
    form = PipelineForm.from_dict(cfg["form"])
    _check_ltm_form(form)
    return form, attempts, (_seconds(backoff[0]), _seconds(backoff[1]))


def load_skill(name: str, home: Optional[Union[str, Path]] = None, *, builtin: bool = False) -> Skill:
    """The skill ``name`` as its files are now: from ``home`` (default $BLAST_HOME) if it has one,
    else the built-in. ``builtin`` skips the home. SkillError if it cannot be used."""
    path = BUILTIN_DIR / name
    if not builtin:
        custom = default_home(str(home) if home is not None else None) / "pipelines" / name
        if custom.exists() or custom.is_symlink():  # a broken link is an error, not the built-in
            path = custom
    try:
        raw = [(path / f).read_bytes() for f in FILES]
        text, gate, main = map(_text, raw)
        config = yaml.safe_load(text)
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
    return Skill(path, config, form, gate, main, _digest(FILES, raw), attempts, backoff, inputs)


def _text(data: bytes) -> str:
    return data.decode("utf-8").replace("\r\n", "\n")


def _digest(names: Tuple[str, ...], raw: Any) -> str:
    digest = hashlib.sha256()
    for filename, data in zip(names, raw):
        digest.update(f"{filename}\0{len(data)}\0".encode() + data)
    return digest.hexdigest()


__all__ = ["INPUTS", "Prompts", "Skill", "SkillError", "load_skill"]
