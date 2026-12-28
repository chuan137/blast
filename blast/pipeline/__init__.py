"""Process pipeline: extracted agent turns -> long-term memory, in two stages.

    1. Gate    a light LLM engine answers yes/no: is anything in the turn worth keeping?
    2. Writer  a real LLM engine writes the memories for the turns the gate kept

It reads ``turn.extracted`` from the bus (published by blast.extract) and reports on the
``pipeline`` channel. Engines are pluggable (``claude:``, ``anthropic:``, ``openai:``);
see engines.py. Prompts (one pair per input, plus the root pair), output form and defaults are the ltm skill (blast/pipelines/ltm/, or
$BLAST_HOME/pipelines/ltm/; skill.py). Design: docs/design/extract-pipeline.md.

    from blast.pipeline import build_pipeline
    build_pipeline("~/.blast").run()
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Union

from .board_audit import AuditSink, BoardAudit
from .engines import (AnthropicEngine, ClaudeCLIEngine, EngineError, FunctionEngine, LLMEngine, OpenAIEngine,
                      engine_from_spec, parse_json)
from .executor import StagedPipeline
from .form import FormError, PipelineForm
from .ledger import Ledger
from .runner import DEFAULT_EXTRACTORS, OUT_CHANNEL, SOURCE_CHANNEL, TURN_TYPE, Pipeline, PipelineThread
from .sinks import build_sink
from .skill import Skill, SkillError, load_skill
from .sources import BusSource, build_source, register_source
from .stages import Gate, JsonlSink, Memory, MemorySink, StagingSink, Verdict, Writer, parse_memories, parse_verdict


def build_pipeline(home: Union[str, Path], *, bus: Any = None, gate: Optional[Union[str, LLMEngine]] = None,
                   writer: Optional[Union[str, LLMEngine]] = None, embedder: Any = None,
                   dry_run: Optional[Union[str, Path]] = None, gate_on_error: str = "retry",
                   consumer: str = "pipeline", extractors: tuple = DEFAULT_EXTRACTORS,
                   include: tuple = ()) -> Pipeline:
    """A pipeline on a home's bus (or ``bus``) writing candidates to staging (memory/staging.py), or to
    the ``dry_run`` file instead. Engines are given as specs or objects; the ones not given, and the retry
    settings, are the ltm skill's (SkillError if it cannot be loaded). A dry run keeps its own ledger
    and cursor (``<consumer>.dry-run``), starting from the real cursor, which it never moves.
    ``include`` (dry runs only) names inputs (``lead``, ``explorer``) to read whatever their switches say."""
    from ..bus import LocalBus
    home = Path(home).expanduser()
    skill = load_skill("ltm", home=home)
    gate = gate or skill.config["engine"]["gate"]
    writer = writer or skill.config["engine"]["main"]
    g = engine_from_spec(gate) if isinstance(gate, str) else gate
    w = engine_from_spec(writer) if isinstance(writer, str) else writer
    sink = build_sink("jsonl" if dry_run else "staging", home=home, path=dry_run, embedder=embedder)
    return Pipeline(bus or LocalBus(home), Gate(g, on_error=gate_on_error), Writer(w), sink, home=home,
                    consumer=consumer, extractors=extractors, dry_run=bool(dry_run),
                    max_attempts=skill.max_attempts, backoff=skill.backoff, include=include)


__all__ = ["AnthropicEngine", "AuditSink", "BoardAudit", "ClaudeCLIEngine", "DEFAULT_EXTRACTORS", "EngineError",
           "FormError", "FunctionEngine", "Gate", "JsonlSink", "LLMEngine", "Ledger", "Memory", "MemorySink", "OUT_CHANNEL",
           "OpenAIEngine", "Pipeline", "PipelineForm", "PipelineThread", "SOURCE_CHANNEL", "Skill", "SkillError", "StagedPipeline", "StagingSink", "TURN_TYPE", "Verdict", "Writer",
           "BusSource", "build_pipeline", "build_source", "register_source", "engine_from_spec", "load_skill", "parse_json", "parse_memories", "parse_verdict"]
