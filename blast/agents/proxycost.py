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


def _first_call(usage: Mapping[str, Any]) -> Dict[str, int]:
    """``first_call_in`` (uncached input, cache writes included) and ``first_call_cr`` (cache read) of one
    call's usage. A count the call did not capture is left out; a captured 0 stays."""
    def count(key: str) -> Optional[int]:
        v = usage.get(key)
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    fresh, read = count("input_tokens"), count("cache_read_input_tokens")
    return {**({} if fresh is None else {"first_call_in": fresh + (count("cache_creation_input_tokens") or 0)}),
            **({} if read is None else {"first_call_cr": read})}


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
    last_ctx: Dict[str, int] = {}  # per model: the prompt size of its latest call
    first: Dict[str, Any] = {}  # per model: (ts, the first_call_* counts it captured) of its earliest call
    calls = 0
    for e in events:
        d = e.data
        if d.get("session_id") != session_id or e.ts < since or (until is not None and e.ts > until):
            continue
        u = d.get("usage")
        if not isinstance(u, dict):
            continue
        calls += 1
        model = str(d.get("model") or "unknown")
        m = per_model.setdefault(model, dict.fromkeys(KINDS, 0))
        ctx = 0
        for k, src in _SRC:
            v = u.get(src)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                usage[k] += int(v)
                m[k] += int(v)
                if k != "out":
                    ctx += int(v)
        if ctx:
            last_ctx[model] = ctx
            if model not in first or e.ts < first[model][0]:
                first[model] = (e.ts, _first_call(u))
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
    # Side calls (titles, summaries) share the session id: take the model that did the bulk of the work.
    main = max(last_ctx, key=lambda k: sum(per_model[k].values()), default=None)
    return {"usage": usage, "models": models, "calls": calls,
            **({"last_ctx_tokens": last_ctx[main], **first[main][1]} if main else {}),
            "cost_usd": None if total is None else round(total, 7)}


def recovered_fields(rec: Dict[str, Any]) -> Dict[str, Any]:
    """The AGENT_FINISHED ``data`` fields a recovery adds (the cost itself goes in ``cost_usd``)."""
    return {"usage": rec["usage"], **({"models": rec["models"]} if rec["models"] else {}),
            "cost_estimated": True, "recovered_from": "proxy", "api_calls": rec["calls"],
            **({"last_ctx_tokens": rec["last_ctx_tokens"]} if rec.get("last_ctx_tokens") else {}),
            **{k: rec[k] for k in ("first_call_in", "first_call_cr") if k in rec}}


def fuller_usage(usage: Optional[Dict[str, Any]], rec: Optional[Dict[str, Any]]) -> Optional[Dict[str, int]]:
    """The proxy's usage when it saw more tokens than the result's ``usage`` (Claude's result can cover
    only its last turn), else None. The cost stays Claude's own ``total_cost_usd``."""
    if not rec:
        return None
    mine = sum(v for v in (usage or {}).values() if isinstance(v, (int, float)) and not isinstance(v, bool))
    return dict(rec["usage"]) if sum(rec["usage"].values()) > mine else None


def live(home: Path, run: Dict[str, Any], now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Spend so far of a run still in flight (a ``run_summary``): ``{"calls", "usage", "cost_usd"}`` from
    the proxy, or None."""
    t0 = run.get("started_at")
    if not isinstance(t0, (int, float)):
        return None
    rec = recover(home, run.get("session_id"), t0, now)
    return {"calls": rec["calls"], "usage": rec["usage"], "cost_usd": rec["cost_usd"]} if rec else None
