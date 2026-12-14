"""Recover what a run cost when the agent's own result never arrived.

``claude -p --output-format json`` reports ``total_cost_usd`` only when the process ends cleanly. A run
that is killed (abandon, timeout, server restart reconciled as ``orphaned_run``) leaves no result, yet
its API calls were made and recorded on the ``extract`` channel, by the capture proxy or by native
collection. This module adds them up for one session inside a time window; ``blast.agents.usage``
counts each reply once.

Tokens are as recorded. The dollar figure is an estimate from per-model rates, so a recovered cost is
always marked ``cost_estimated``. The Claude rates were fitted to costs Claude Code itself reported for
earlier runs; override or extend them in ``$BLAST_HOME/prices.json``:
``{"claude-sonnet-5-5": {"in": 2.08, "cache_write": 2.6, "cache_read": 0.208, "out": 10.4}}`` (USD per
million tokens). A Codex model is priced at the Codex rates (``codex_rates``).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from ..core import config
from . import usage as ledger
from .runtimes import codex_rates

log = logging.getLogger("blast.agents")

KINDS = ("in", "cache_write", "cache_read", "out")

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


def _rates(home: Path, model: str, prices: Mapping[str, Mapping[str, float]]) -> Optional[Mapping[str, float]]:
    best = max((p for p in prices if model.startswith(p)), key=len, default=None)
    if best:
        return prices[best]
    if model != "codex" and not model.startswith("codex:"):
        return None
    try:
        overrides = config.codex_rate_overrides(Path(home))
    except Exception:  # unreadable settings: the built-in rates
        overrides = {}
    rin, cached, out = codex_rates(model, overrides)
    return {"in": rin, "cache_write": 0.0, "cache_read": cached, "out": out}


def recover(home: Path, session_id: Optional[str], since: float, until: Optional[float] = None,
            *, model: Optional[str] = None, project: Optional[str] = None,
            run_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """What ``session_id`` was seen to spend in ``[since, until]`` (epoch seconds), or None when nothing
    was. ``{"usage": {in, cache_write, cache_read, out}, "models": {model: usd}, "calls": n,
    "cost_usd": usd or None, "source": "proxy" | "native" | "proxy+native"}``, plus, when they apply,
    ``usage_estimated``, ``usage_missing`` (token kinds not reported) and ``session_usage`` (the Codex
    thread total after the window) and ``session_id`` (the thread the run turned out to use, when it is not
    the one given). ``project`` and ``run_id`` (the AGENT_STARTED id) also find the native records of a run
    whose thread id was not known at its start. ``model`` is the run's, for records that name none. ``cost_usd`` is
    None when a model has no rate; ``models`` then leaves it out. Never raises: a missing or unreadable
    channel is no recovery."""
    run = (project, run_id) if project and run_id else None
    if not session_id and not run:
        return None
    try:
        records = ledger.session_records(home, session_id, run)
    except Exception:  # a bad channel must not break finishing a run
        log.exception("proxycost: cannot read the %s channel", ledger.CHANNEL)
        return None
    records, uncertain = ledger.once([r for r in records
                                      if r["at"] >= since and (until is None or r["at"] <= until)])
    usage = dict.fromkeys(KINDS, 0)
    per_model: Dict[str, Dict[str, int]] = {}
    for r in records:
        name = str(r["model"] or (model if model and model.startswith("codex") else "unknown"))
        m = per_model.setdefault(name, dict.fromkeys(KINDS, 0))
        for k in KINDS:
            usage[k] += r["tokens"][k] or 0
            m[k] += r["tokens"][k] or 0
    if not any(usage.values()):
        return None
    prices = load_prices(home)
    models: Dict[str, float] = {}
    total: Optional[float] = 0.0
    for name, t in per_model.items():
        rates = _rates(home, name, prices)
        if rates is None:
            total = None
            continue
        usd = sum(t[k] * float(rates.get(k, 0.0)) for k in KINDS) / 1e6
        models[name] = round(usd, 4)
        if total is not None:
            total += usd
    missing = ledger.missing(records)
    session_usage = ledger.cumulative(records)
    threads = {r["session"] for r in records} - {session_id, ""}
    return {"usage": usage, "models": models, "calls": len(records),
            "cost_usd": None if total is None else round(total, 7),
            "source": "+".join(sorted({s for r in records for s in r["sources"]}, reverse=True)),
            **({"usage_estimated": True} if uncertain or any(r["estimated"] for r in records) else {}),
            **({"session_id": threads.pop()} if len(threads) == 1 else {}),
            **({"usage_missing": missing} if missing else {}),
            **({"session_usage": session_usage} if session_usage else {})}


def recovered_fields(rec: Dict[str, Any]) -> Dict[str, Any]:
    """The AGENT_FINISHED ``data`` fields a recovery adds (the cost itself goes in ``cost_usd``)."""
    return {"usage": rec["usage"], **({"models": rec["models"]} if rec["models"] else {}),
            "cost_estimated": True, "recovered_from": rec["source"], "api_calls": rec["calls"],
            **{k: rec[k] for k in ("usage_estimated", "usage_missing", "session_usage") if k in rec}}


def fuller_usage(usage: Optional[Dict[str, Any]], rec: Optional[Dict[str, Any]]) -> Optional[Dict[str, int]]:
    """The recorded usage when it saw more tokens than the result's ``usage`` (Claude's result can cover
    only its last turn), else None. The cost stays Claude's own ``total_cost_usd``."""
    if not rec:
        return None
    mine = sum(v for v in (usage or {}).values() if isinstance(v, (int, float)) and not isinstance(v, bool))
    return dict(rec["usage"]) if sum(rec["usage"].values()) > mine else None


def live(home: Path, run: Dict[str, Any], now: Optional[float] = None,
         *, project: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Spend so far of a run still in flight (a ``run_summary``): ``{"calls", "usage", "cost_usd"}`` from
    the records so far, or None."""
    t0 = run.get("started_at")
    if not isinstance(t0, (int, float)):
        return None
    rec = recover(home, run.get("session_id"), t0, now, model=run.get("model"),
                  project=project, run_id=run.get("started"))
    return {"calls": rec["calls"], "usage": rec["usage"], "cost_usd": rec["cost_usd"]} if rec else None
