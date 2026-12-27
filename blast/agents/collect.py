"""Which capture one scheduled run gets, and the native collector (docs/design/agent-runtime.md).

``BLAST_CAPTURE`` in the run's host environment picks it, independently of the sandbox mode:

    proxy    (default) Claude Code runs under ``blast wrap``; nothing here collects
    native   no proxy; the runner decodes the process's own output and publishes it
    off      neither (``BLAST_NO_CAPTURE=1`` means this too)

Exactly one of them produces a run's learning events. An isolated run has no proxy, and in ``native``
it publishes usage only: native capture never learns from an isolated run. What an isolated run does
contribute to the LTM is read from the copy of its transcripts (``blast.extract.scan``).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from ..bus import BUS_URL_ENV, Bus, LocalBus, open_bus
from ..extract.interactive import COLLECTOR
from ..extract.native import EXTRACTOR, ClaudeStream, CodexStream, Identity
from . import usage as ledger

log = logging.getLogger("blast.agents")

CAPTURE_ENV = "BLAST_CAPTURE"
NO_CAPTURE_ENV = "BLAST_NO_CAPTURE"  # set to 1 (or true/yes): no LTM extraction
# Set in a natively collected child, so that a ``blast hook capture`` in its settings stays quiet.
COLLECTED_ENV = "BLAST_COLLECTED"
PROXY, NATIVE, OFF = "proxy", "native", "off"


def mode(env: Mapping[str, str]) -> str:
    """The capture of a run whose host environment is ``env``; an unknown value keeps the proxy."""
    if str(env.get(NO_CAPTURE_ENV, "")).strip().lower() in ("1", "true", "yes"):
        return OFF
    value = str(env.get(CAPTURE_ENV, "")).strip().lower() or PROXY
    if value not in (PROXY, NATIVE, OFF):
        log.warning("%s=%r is not one of proxy, native, off: using proxy", CAPTURE_ENV, value)
        return PROXY
    return value


@dataclass(frozen=True)
class Plan:
    """What the runner decided at spawn time for a natively collected run."""
    prompt: str
    turns: bool                 # publish learning turns (not for an isolated run)
    bus_url: Optional[str]      # where turns go; usage always stays in the home, where cost is read


class Collector:
    """Feeds one run's output lines to its adapter. Usage is published as it is observed (live cost,
    orphan recovery), turns once, by ``close``. Publishing never raises."""

    def __init__(self, home: Path, identity: Identity, plan: Plan, *, resumed: bool = False,
                 baseline: Optional[Dict[str, int]] = None) -> None:
        self.home, self.plan = Path(home), plan
        self.adapter = (CodexStream(identity, prompt=plan.prompt, resumed=resumed, baseline=baseline)
                        if identity.agent == "codex" else ClaudeStream(identity, prompt=plan.prompt))
        self.lossy = False
        self.sent_messages: set = set()  # the replies of the turns that reached the bus
        self._sent: Dict[str, Dict[str, Any]] = {}
        self._closed = False

    def feed(self, line: str) -> None:
        self.adapter.feed(line)
        self._publish_usage()

    def lost(self) -> None:
        """Some lines never arrived: no turn is known to be whole."""
        self.lossy = True

    def close(self) -> None:
        """Publish what is left and the run's turns; a second call does nothing."""
        if self._closed:
            return
        self._closed = True
        self._publish_usage()
        if not self.plan.turns:
            return
        try:
            bus: Bus = open_bus(self.home, self.plan.bus_url or "local")
            turns, messages = self.adapter.turns(lossy=self.lossy), self.adapter.message_ids()
        except Exception:
            log.exception("native capture: cannot publish the turns of run %s", self.adapter.identity.run_id)
            return
        for turn in turns:
            if not (turn["transcript"] or turn["tools"]):
                continue
            try:
                bus.publish(ledger.CHANNEL, "turn.extracted", {**turn, "collector": COLLECTOR}, source=EXTRACTOR)
            except Exception:
                log.exception("native capture: cannot publish turn %s of run %s", turn["turn_id"],
                              self.adapter.identity.run_id)
                continue
            self.sent_messages |= messages[turn["turn_id"]]

    def _publish_usage(self) -> None:
        try:
            changed = [r for r in self.adapter.usage() if self._sent.get(r["event_id"]) != r]
            if not changed:
                return
            bus = LocalBus(self.home)
            for record in changed:
                if ledger.publish(bus, [record]):
                    self._sent[record["event_id"]] = record
        except Exception:
            log.exception("native capture: cannot publish usage of run %s", self.adapter.identity.run_id)


__all__ = ["BUS_URL_ENV", "CAPTURE_ENV", "COLLECTED_ENV", "COLLECTOR", "Collector", "NATIVE", "NO_CAPTURE_ENV",
           "OFF", "PROXY", "Plan", "mode"]
