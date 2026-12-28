"""Server-wide settings, kept in ``$BLAST_HOME/settings.json`` beside the projects.

One scheduler serves every project, so these are not per task (a task's own file is
``core/settings.py``). The file is sparse: it holds only what a person changed, in the shape

    {"roles": {"<role>": {"model": "opus", "effort": "high", "timeout": 600, "max_running": 2, "resume_within": 3600}},
     "max_attempts": 3, "comment_budget_usd": 1.0, "new_task": {"max_cost_usd": 5.0}}

Precedence for a value: built-in default < settings.json < an explicit ``blast-server`` flag (a flag
pins its key: it is shown read-only and a change is refused). A task's own settings and an item's
own fields win over all of these where they apply (``max_attempts``). Projects may override role models and effort.

``KEYS`` is the one table: type, default, bounds, the flag that can pin it and when a change takes
effect. This module reads, checks and writes the file and nothing else: it imports nothing from the
board (the role model lists are read late, as ``core/settings.py`` does).
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

CONFIG_FILE = "settings.json"
ROLES = ("planner", "explorer", "implementer", "tester", "reviewer")

DEFAULT_LANGUAGE = "en"
EFFORTS = ("low", "medium", "high")

EFFECT_RUN = "next run"            # the next run of the role (or the next gate check) uses it
EFFECT_DECLARE = "next declare"    # tasks declared from now on; existing tasks keep theirs
EFFECT_RESTART = "restart"         # read once at process start

SOURCE_DEFAULT, SOURCE_FILE, SOURCE_FLAG = "default", "file", "flag"


@dataclass(frozen=True)
class Key:
    key: str
    label: str
    type: str                       # "model" | "effort" | "float" | "int" | "bool" | "language"
    default: Any
    min: Optional[float] = None
    max: Optional[float] = None
    flag: Optional[str] = None      # the blast-server flag that pins it
    effect: str = EFFECT_RUN
    role: Optional[str] = None      # for "model": whose model list applies

    open_range: bool = False        # bounds exclusive on both sides (a cost: 0 < x < max)


def _role_keys() -> List[Key]:
    from .fleet import builtin_coding_fleet

    roles = builtin_coding_fleet().roles
    flagged = {"planner", "explorer", "implementer", "reviewer"}
    out: List[Key] = []
    for r in ROLES:
        role = roles[r]
        out.append(Key(f"roles.{r}.model", f"{r} model", "model", role.default_model, role=r,
                       flag=f"--{r}-model" if r in flagged else None))
        out.append(Key(f"roles.{r}.effort", f"{r} effort", "effort", role.effort))
        out.append(Key(f"roles.{r}.timeout", f"{r} timeout (s)", "float", float(role.timeout), 60, 7200,
                       flag=f"--{r}-timeout" if r in flagged else None))
        if r in ("explorer", "implementer"):
            out.append(Key(f"roles.{r}.max_running", f"{r} runs at a time", "int", int(role.max_running), 1, 8,
                           flag=f"--{r}-max"))
        if role.kind == "director":
            out.append(Key(f"roles.{r}.resume_within", f"{r} warm-starts from a session younger than (s)", "float",
                           role.resume_within, 0, 86400))
    return out


KEYS: Dict[str, Key] = {k.key: k for k in [
    *_role_keys(),
    Key("lang", "Default agent language", "language", DEFAULT_LANGUAGE),
    Key("ltm.index_inject", "add the project memory index to agent system prompts", "bool", False),
    Key("max_attempts", "attempts per item (3 unless the item says otherwise; a task's own setting wins)", "int", 3, 1, 20),
    Key("session.compact", "compact a large Claude session before resuming it", "bool", True),
    Key("session.compact_ctx_tokens", "compact from this context size (tokens; 0: never)", "int", 100_000, 0, 2_000_000),
    Key("session.compact_timeout", "compaction timeout (s)", "float", 300.0, 30, 1800),
    Key("comment_budget_usd", "comment-turn budget (USD)", "float", 1.0, 0, 1e6, open_range=True),
    Key("new_task.max_cost_usd", "cost cap of new tasks (USD)", "float", 5.0, 0, 1e6, open_range=True, effect=EFFECT_DECLARE),
    # Codex reports tokens only; its runs' cost is estimated at these USD per 1M tokens. The defaults are the
    # bare ``codex`` row of agents/runtimes.py CODEX_RATES (kept in step by a test); a value set here
    # overrides that column for every Codex model.
    Key("codex_rates.input", "Codex uncached input (USD per 1M tokens, estimate)", "float", 1.25, 0, 1e4),
    Key("codex_rates.cached_input", "Codex cached input (USD per 1M tokens, estimate)", "float", 0.125, 0, 1e4),
    Key("codex_rates.output", "Codex output (USD per 1M tokens, estimate)", "float", 10.0, 0, 1e4),
]}


def codex_rate_overrides(home: Path) -> Dict[str, float]:
    """The Codex rates a person set in settings.json ({"input": x, ...}); {} when none is (the runtime's
    own per-model table applies)."""
    out: Dict[str, float] = {}
    for dotted, (v, source) in resolve(read_config(home)).items():
        if dotted.startswith("codex_rates.") and source != SOURCE_DEFAULT:
            out[dotted[len("codex_rates."):]] = float(v)
    return out


class PinnedError(ValueError):
    """A key the server's own flag pins (the API answers 409)."""


def config_path(home: Path) -> Path:
    return Path(home) / CONFIG_FILE


def _extra_role_keys(rdef: Any) -> List[Key]:
    r = rdef.name
    out: List[Key] = [
        Key(f"roles.{r}.model", f"{r} model", "model", rdef.default_model, role=r),
        Key(f"roles.{r}.effort", f"{r} effort", "effort", rdef.effort),
        Key(f"roles.{r}.timeout", f"{r} timeout (s)", "float", float(rdef.timeout), 60, 7200),
        Key(f"roles.{r}.max_running", f"{r} runs at a time", "int", int(rdef.max_running), 1, 8),
    ]
    if rdef.kind == "director":
        out.append(Key(f"roles.{r}.resume_within", f"{r} warm-starts from a session younger than (s)", "float",
                       float(rdef.resume_within if rdef.resume_within is not None else 3600.0), 0, 86400))
    return out


def keys_for(home: Optional[Path] = None) -> Dict[str, Key]:
    """``KEYS`` plus per-role keys for any custom roles defined in ``home``'s fleets or projects."""
    if home is None:
        return KEYS
    from .fleet import all_known_roles
    out = dict(KEYS)
    for rname, rdef in all_known_roles(home).items():
        for k in _extra_role_keys(rdef):
            out.setdefault(k.key, k)
    return out


def defaults(home: Optional[Path] = None) -> Dict[str, Any]:
    return {k: v.default for k, v in keys_for(home).items()}


def model_choices(role: str, home: Optional[Path] = None) -> Tuple[str, ...]:
    from .settings import model_roles  # late: the board's role table
    found = model_roles().get(role)
    if found is not None:
        return tuple(found)
    if home is not None:
        from .fleet import all_known_roles
        rdef = all_known_roles(home).get(role)
        if rdef is not None:
            return tuple(rdef.models)
    return ()


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _normalise(k: Key, v: Any, *, strict: bool, home: Optional[Path] = None) -> Any:
    """``v`` as ``k``'s type, or ValueError. Not ``strict`` (reading a hand-edited file): no model list check."""
    if k.type == "language":
        from .projects import check_lang
        return check_lang(v)
    if k.type == "bool":
        if not isinstance(v, bool):
            raise ValueError(f"{k.key} must be true or false")
        return v
    if k.type == "effort":
        if v not in EFFORTS:
            raise ValueError(f"{k.key} must be one of {', '.join(EFFORTS)}")
        return v
    if k.type == "model":
        if not isinstance(v, str) or not v:
            raise ValueError(f"{k.key} must be a model name")
        from ..core.items import model_allowed  # late: the board's role table (codex also admits codex:<model>)
        from ..policy import codex_srt_refusal
        if strict and codex_srt_refusal(v):
            raise ValueError(f"{k.key}: {codex_srt_refusal(v)}")
        choices = model_choices(k.role or "", home)
        if strict and not model_allowed(v, choices):
            raise ValueError(f"{k.key} must be one of {', '.join(choices)}")
        return v
    if k.type == "int":
        if isinstance(v, bool) or not isinstance(v, int):
            if isinstance(v, float) and v.is_integer() and not strict:
                v = int(v)
            else:
                raise ValueError(f"{k.key} must be a whole number")
    elif not _number(v) or (isinstance(v, float) and not math.isfinite(v)):
        raise ValueError(f"{k.key} must be a number")
    lo, hi = k.min, k.max
    if lo is not None and (v <= lo if k.open_range else v < lo) or hi is not None and (v >= hi if k.open_range else v > hi):
        raise ValueError(f"{k.key} must be {'above' if k.open_range else 'from'} {lo:g} "
                         f"{'and below' if k.open_range else 'to'} {hi:g}")
    return float(v) if k.type == "float" else int(v)


def flatten(raw: Any) -> Dict[str, Any]:
    """The dotted keys of a nested config dict ({"roles": {"explorer": {"model": x}}} -> roles.explorer.model)."""
    out: Dict[str, Any] = {}

    def walk(node: Any, prefix: str) -> None:
        if isinstance(node, dict):
            for name, child in node.items():
                walk(child, f"{prefix}.{name}" if prefix else str(name))
        elif prefix:
            out[prefix] = node
    walk(raw, "")
    return out


def nest(flat: Mapping[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for dotted, v in flat.items():
        node = out
        *parents, leaf = dotted.split(".")
        for p in parents:
            node = node.setdefault(p, {})
        node[leaf] = v
    return out


def clean_config(raw: Any, home: Optional[Path] = None) -> Dict[str, Any]:
    """The valid known entries of ``raw`` as a nested dict; anything else (a hand edit gone wrong) is left out."""
    keys = keys_for(home)
    flat: Dict[str, Any] = {}
    for dotted, v in flatten(raw).items():
        k = keys.get(dotted)
        if k is None:
            continue
        try:
            flat[dotted] = _normalise(k, v, strict=False, home=home)
        except ValueError:
            pass
    return nest(dict(sorted(flat.items())))


def read_config(home: Path) -> Dict[str, Any]:
    """The nested contents of ``$BLAST_HOME/settings.json``; {} when it is absent or unreadable."""
    try:
        with open(config_path(home), "r", encoding="utf-8") as f:
            return clean_config(json.load(f), home)
    except (OSError, ValueError):
        return {}


def checked_config(home: Path) -> Dict[str, Any]:
    """Read the operator's file, rejecting malformed or unknown settings before startup."""
    path = config_path(home)
    keys = keys_for(home)

    def validate(node: Any, prefix: str = "") -> None:
        if not isinstance(node, dict):
            raise ValueError(f"{prefix or 'settings'} must be an object")
        for name, value in node.items():
            key = prefix + name
            if "." in name:
                raise ValueError(f"expected nested settings for {key!r}")
            if key in keys:
                _normalise(keys[key], value, strict=True, home=home)
            elif any(k.startswith(key + ".") for k in keys):
                validate(value, key + ".")
            else:
                raise ValueError(f"unknown setting {key!r}")

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        validate(raw)
        return clean_config(raw, home)
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as error:
        raise ValueError(f"{path}: {error}") from error


def write_config(home: Path, cfg: Mapping[str, Any]) -> None:
    """Replace the file in one rename: a reader sees the old file or the new."""
    path = config_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(CONFIG_FILE + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(clean_config(dict(cfg), home), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def file_mtime(home: Path) -> float:
    """The file's modification time; 0.0 when absent (a change of this value means it was edited)."""
    try:
        return config_path(home).stat().st_mtime_ns
    except OSError:
        return 0.0


def check_config_changes(changes: Any, pinned: Any = (), home: Optional[Path] = None) -> Dict[str, Any]:
    """``changes`` ({dotted key: value, None = back to the default}) checked and normalised, or ValueError
    saying what is wrong (PinnedError for a key a server flag pins). Everything is checked before any is used."""
    if not isinstance(changes, dict):
        raise ValueError("changes must be an object of key -> value")
    if not changes:
        raise ValueError("nothing to change")
    keys = keys_for(home)
    out: Dict[str, Any] = {}
    for dotted, v in changes.items():
        k = keys.get(dotted)
        if k is None:
            raise ValueError(f"unknown setting {dotted!r}")
        out[dotted] = None if v is None else _normalise(k, v, strict=True, home=home)
    for dotted in out:
        if dotted in pinned:
            flag = keys[dotted].flag or "a flag"
            raise PinnedError(f"{dotted} is set by {flag} on the server; restart the server without it to change it here")
    return out


def merge_config(cfg: Mapping[str, Any], changes: Mapping[str, Any], home: Optional[Path] = None) -> Dict[str, Any]:
    """``cfg`` with ``changes`` (already checked) applied; a None drops the key."""
    flat = flatten(cfg)
    for dotted, v in changes.items():
        if v is None:
            flat.pop(dotted, None)
        else:
            flat[dotted] = v
    return clean_config(nest(flat), home)


def resolve(cfg: Mapping[str, Any], pinned: Optional[Mapping[str, Any]] = None,
            home: Optional[Path] = None) -> Dict[str, Tuple[Any, str]]:
    """key -> (value, source): the default, over it the file, over it an explicit server flag (``pinned``)."""
    flat = flatten(cfg)
    pinned = pinned or {}
    out: Dict[str, Tuple[Any, str]] = {}
    for dotted, k in keys_for(home).items():
        if dotted in pinned:
            out[dotted] = (pinned[dotted], SOURCE_FLAG)
        elif dotted in flat:
            out[dotted] = (flat[dotted], SOURCE_FILE)
        else:
            out[dotted] = (k.default, SOURCE_DEFAULT)
    return out


def attempts_default(cfg: Mapping[str, Any], pinned: Optional[Mapping[str, Any]] = None) -> Optional[int]:
    """The server-wide attempt limit for the scheduler: only a value set in settings.json or by a flag; the table
    default (3) is just what the page shows, so with none set each item keeps its own ``max_attempts``."""
    value, source = resolve(cfg, pinned)["max_attempts"]
    return None if source == SOURCE_DEFAULT else value


def values(cfg: Mapping[str, Any], pinned: Optional[Mapping[str, Any]] = None,
           home: Optional[Path] = None) -> Dict[str, Any]:
    return {k: v for k, (v, _) in resolve(cfg, pinned, home=home).items()}


def snowball_threshold(home: Path) -> int:
    """The context size that warns of a session snowball; 0 (compaction off) keeps the built-in one."""
    return int(values(read_config(home))["session.compact_ctx_tokens"])


def default_language(home: Path) -> str:
    return read_config(home).get("lang", DEFAULT_LANGUAGE)


def new_task_max_cost(home: Path) -> float:
    """The cost cap a task is declared with when none is given."""
    return float(values(read_config(home))["new_task.max_cost_usd"])
