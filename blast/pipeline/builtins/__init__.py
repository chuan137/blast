"""Hooks built into blast, named ``builtin:<name>`` in a pipeline.yaml.

A builtin is ``fn(data, env) -> dict``. ``data`` is what a script hook reads on stdin:
``{"source": ..., "stages": {name: output}, "with": {...}}``.

The registry is explicit: a module here registers with ``@builtin`` and is named in ``_MODULES``.
Nothing is found by scanning a directory, so no file can add itself.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Tuple

_MODULES: Tuple[str, ...] = ("board", "board_audit")  # modules of this package that register builtins

_TYPES = {"str": (str,), "int": (int,), "float": (int, float), "bool": (bool,), "list": (list,)}


@dataclass(frozen=True)
class HookEnv:
    """What a builtin may know about its run."""

    home: Path
    pipeline: str
    stream: str
    unit_id: str
    clock: Callable[[], float]


@dataclass(frozen=True)
class SinkHookEnv(HookEnv):
    """What the executor passes: also the pipeline's sink, for a builtin that reads earlier results."""

    sink: Any = None


@dataclass(frozen=True)
class Builtin:
    name: str
    params: Mapping[str, Mapping[str, Any]]  # name -> {type, required, default}
    fn: Callable[[Dict[str, Any], HookEnv], Dict[str, Any]]

    def __call__(self, data: Dict[str, Any], env: HookEnv) -> Dict[str, Any]:
        return self.fn(data, env)

    def check_with(self, values: Mapping[str, Any]) -> None:
        """ValueError naming the parameter if ``values`` does not fit ``params``."""
        unknown = sorted(str(k) for k in set(values) - set(self.params))
        if unknown:
            raise ValueError(f"builtin:{self.name}: unknown parameters: {', '.join(unknown)}")
        for name, spec in self.params.items():
            if name not in values:
                if spec.get("required"):
                    raise ValueError(f"builtin:{self.name}: parameter {name!r} is required")
                continue
            value, kind = values[name], spec["type"]
            if not isinstance(value, _TYPES[kind]) or (isinstance(value, bool) and kind != "bool"):
                raise ValueError(f"builtin:{self.name}: parameter {name!r} must be {kind}, got {value!r}")


_REGISTRY: Dict[str, Builtin] = {}


def builtin(name: str, *, params: Mapping[str, Mapping[str, Any]]) -> Callable:
    """Register the decorated function as ``builtin:<name>``."""

    def register(fn: Callable) -> Callable:
        if name in _REGISTRY:
            raise ValueError(f"builtin {name!r} is already registered")
        bad = sorted(k for k, spec in params.items() if spec.get("type") not in _TYPES)
        if bad:
            raise ValueError(f"builtin {name!r}: parameter types are {', '.join(_TYPES)}: {', '.join(bad)}")
        _REGISTRY[name] = Builtin(name, dict(params), fn)
        return fn

    return register


def get_builtin(name: str) -> Builtin:
    """The builtin ``name``; ValueError if there is none."""
    if name not in _REGISTRY:
        raise ValueError(f"unknown builtin: {name!r}")
    return _REGISTRY[name]


for _module in _MODULES:
    importlib.import_module(f"{__name__}.{_module}")


__all__ = ["Builtin", "HookEnv", "SinkHookEnv", "builtin", "get_builtin"]
