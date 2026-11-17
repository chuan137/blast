"""Recover what a run cost from the capture proxy when Claude Code's own result never arrived.

``claude -p --output-format json`` reports ``total_cost_usd`` only when the process ends cleanly. A run
that is killed (abandon, timeout, server restart reconciled as ``orphaned_run``) leaves no result, yet
its API calls were made and the capture proxy logged each one (``exchange.captured`` on the ``extract``
channel, with the Claude session id and the usage). This module adds those calls up for one session
inside a time window.

Tokens are exact (they are the proxy's own record). The dollar figure is an estimate from per-model
rates, so a recovered cost is always marked ``cost_estimated``. The rates were fitted to costs Claude Code
itself reported for earlier runs; override or extend them in ``$BLAST_HOME/prices.json``:
``{"claude-sonnet-5-5": {"in": 2.08, "cache_write": 2.6, "cache_read": 0.208, "out": 10.4}}`` (USD per
million tokens).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from ..bus import LocalBus

log = logging.getLogger("blast.agents")

CHANNEL = "extract"
KINDS = ("in", "cache_write", "cache_read", "out")
_SRC = (("in", "input_tokens"), ("cache_write", "cache_creation_input_tokens"),
        ("cache_read", "cache_read_input_tokens"), ("out", "output_tokens"))

# USD per million tokens, by model-name prefix (longest prefix wins). Fitted, not published prices.
DEFAULT_PRICES: Dict[str, Dict[str, float]] = {
    "claude-sonnet-5-5": {"in": 2.08, "cache_write": 2.6, "cache_read": 0.208, "out": 10.4},
    "claude-opus-5-5": {"in": 3.61, "cache_write": 4.51, "cache_read": 0.361, "out": 18.04},
    "claude-fable-5-2": {"in": 9.0, "cache_write": 11.25, "cache_read": 0.9, "out": 45.0},
}


def load_prices(home: Path) -> Dict[str, Dict[str, float]]:
    prices = {k: dict(v) for k, v in DEFAULT_PRICES.items()}
    try:
        extra = json.loads((Path(home) / "prices.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return prices
    if isinstance(extra, dict):
        for model, rates in extra.items():
            if isinstance(rates, dict):
                prices[str(model)] = {**prices.get(str(model), {}), **{
                    k: float(v) for k, v in rates.items() if k in KINDS and isinstance(v, (int, float))}}
    return prices


def _rates(model: str, prices: Mapping[str, Mapping[str, float]]) -> Optional[Mapping[str, float]]:
    best = max((p for p in prices if model.startswith(p)), key=len, default=None)
    return prices[best] if best else None


def recover(home: Path, session_id: Optional[str], since: float, until: Optional[float] = None,
            ) -> Optional[Dict[str, Any]]:
    """What the proxy saw ``session_id`` spend in ``[since, until]`` (epoch seconds), or None when it saw
    nothing. ``{"usage": {in, cache_write, cache_read, out}, "models": {model: usd}, "calls": n,
    "cost_usd": usd or None}``. ``cost_usd`` is None when a model has no rate; ``models`` then leaves it out.
    Never raises: a missing or unreadable channel is no recovery."""
    if not session_id:
        return None
    try:
        events, _ = LocalBus(home).read(CHANNEL, types=["exchange.captured"])
    except Exception:  # a bad channel must not break finishing a run
        log.exception("proxycost: cannot read the %s channel", CHANNEL)
        return None
    usage = dict.fromkeys(KINDS, 0)
    per_model: Dict[str, Dict[str, int]] = {}
    calls = 0
    for e in events:
        d = e.data
        if d.get("session_id") != session_id or e.ts < since or (until is not None and e.ts > until):
            continue
        u = d.get("usage")
        if not isinstance(u, dict):
            continue
        calls += 1
        m = per_model.setdefault(str(d.get("model") or "unknown"), dict.fromkeys(KINDS, 0))
        for k, src in _SRC:
            v = u.get(src)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                usage[k] += int(v)
                m[k] += int(v)
    if not calls or not any(usage.values()):
        return None
    prices = load_prices(home)
    models: Dict[str, float] = {}
    total: Optional[float] = 0.0
    for model, t in per_model.items():
        r = _rates(model, prices)
        if r is None:
            total = None
            continue
        usd = sum(t[k] * float(r.get(k, 0.0)) for k in KINDS) / 1e6
        models[model] = round(usd, 4)
        if total is not None:
            total += usd
    return {"usage": usage, "models": models, "calls": calls,
            "cost_usd": None if total is None else round(total, 7)}


def recovered_fields(rec: Dict[str, Any]) -> Dict[str, Any]:
    """The AGENT_FINISHED ``data`` fields a recovery adds (the cost itself goes in ``cost_usd``)."""
    return {"usage": rec["usage"], **({"models": rec["models"]} if rec["models"] else {}),
            "cost_estimated": True, "recovered_from": "proxy", "api_calls": rec["calls"]}
