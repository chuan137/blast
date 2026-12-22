"""Process pipeline: extracted agent turns -> long-term memory, in two stages.

    1. Gate    a light LLM engine answers yes/no: is anything in the turn worth keeping?
    2. Writer  a real LLM engine writes the memories for the turns the gate kept

It reads ``turn.extracted`` from the bus (published by blast.extract) and reports on the
``pipeline`` channel. Engines are pluggable (``claude:``, ``anthropic:``, ``openai:``);
see engines.py. Design: docs/design/extract-pipeline.md.

    from blast.pipeline import build_pipeline
    build_pipeline("~/.blast", gate="claude:haiku", writer="claude:sonnet").run()
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Union

from .engines import (AnthropicEngine, ClaudeCLIEngine, EngineError, FunctionEngine, LLMEngine, OpenAIEngine,
                      engine_from_spec, parse_json)
from .ledger import Ledger
from .runner import DEFAULT_EXTRACTORS, OUT_CHANNEL, SOURCE_CHANNEL, TURN_TYPE, Pipeline, PipelineThread
from .stages import Gate, JsonlSink, Memory, MemorySink, Verdict, Writer, parse_memories, parse_verdict

DEFAULT_GATE = "claude:haiku"
DEFAULT_WRITER = "claude:sonnet"


def build_pipeline(home: Union[str, Path], *, bus: Any = None, gate: Union[str, LLMEngine] = DEFAULT_GATE,
                   writer: Union[str, LLMEngine] = DEFAULT_WRITER, embedder: Any = None,
                   dry_run: Optional[Union[str, Path]] = None, gate_on_error: str = "retry",
                   consumer: str = "pipeline", extractors: tuple = DEFAULT_EXTRACTORS) -> Pipeline:
    """A pipeline on a home's bus (or ``bus``) writing to its long-term memory, or to the
    ``dry_run`` file instead. Engines are given as specs or objects. A dry run keeps its own ledger
    and cursor (``<consumer>.dry-run``), starting from the real cursor, which it never moves."""
    from ..bus import LocalBus
    home = Path(home).expanduser()
    g = engine_from_spec(gate) if isinstance(gate, str) else gate
    w = engine_from_spec(writer) if isinstance(writer, str) else writer
    sink = JsonlSink(dry_run, home=home, embedder=embedder) if dry_run else MemorySink(home, embedder=embedder)
    return Pipeline(bus or LocalBus(home), Gate(g, on_error=gate_on_error), Writer(w), sink, home=home,
                    consumer=consumer, extractors=extractors, dry_run=bool(dry_run))


__all__ = ["AnthropicEngine", "ClaudeCLIEngine", "DEFAULT_EXTRACTORS", "DEFAULT_GATE", "DEFAULT_WRITER", "EngineError",
           "FunctionEngine", "Gate", "JsonlSink", "LLMEngine", "Ledger", "Memory", "MemorySink", "OUT_CHANNEL",
           "OpenAIEngine", "Pipeline", "PipelineThread", "SOURCE_CHANNEL", "TURN_TYPE", "Verdict", "Writer",
           "build_pipeline", "engine_from_spec", "parse_json", "parse_memories", "parse_verdict"]
