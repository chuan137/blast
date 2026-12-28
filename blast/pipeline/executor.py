"""The executor: it walks a skill's stages for one unit of a ledger.

For each stage: ``when`` (false: the output is null and the stage is recorded as passed over), run,
check, save, record OK, then ``stop_if``, which ends the unit (``skipped`` after a hook, ``dropped``
after an llm or agent stage). A saved stage is never run again.

``Executor`` holds what every pipeline shares: which unit is next, retries, the circuit and the digest
rule. ``StagedPipeline`` runs the declared stages of a general skill over units its caller submits.
The ltm pipeline (runner.py) is another ``Executor``, adapting the same walk to its prompts, events
and result files.
"""
from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from ..core.common import xml_section
from ..core.gittree import WORKTREES_DIR
from ..extract.textstream import _redact, env_secrets
from ..setup.projects import TASK_DIR_RE, load_project
from .builtins import SinkHookEnv, get_builtin
from .conditions import parse_condition
from .engines import EngineError, LimitError, LLMEngine, ReadOnlyAgentEngine, engine_from_spec, parse_json
from .form import PipelineField, PipelineForm
from .hooks import MAX_OUTPUT, TIMEOUT, run_script
from .ledger import Ledger, Unit
from .sinks import build_sink, redact_value
from .skill import Skill, SkillError, Stage, load_skill

log = logging.getLogger("blast.pipeline")

_STOPPED = ("skipped", "dropped")


class StageError(Exception):
    """A stage of a unit failed. ``kind``: "engine" (no answer), "output" (counted) or "sink".
    ``answered`` False: an "output" failure that says nothing about the engine, which gave no answer.
    ``timed_out``: it was called and did not answer in time, so its next probe waits."""

    def __init__(self, stage: str, engine: Optional[str], kind: str, error: BaseException,
                 cost: Optional[float] = None, *, answered: bool = True, timed_out: bool = False):
        super().__init__(str(error))
        self.stage, self.engine, self.kind, self.error, self.cost = stage, engine, kind, error, cost
        self.answered, self.timed_out = answered, timed_out


class _Blocked(Exception):
    """The next engine's circuit is open and no probe is due."""


class Attempt:
    """One pass over a unit's stages. This base keeps everything in memory; ``has``, ``stored`` and
    ``put`` say where a stage's output lives in ``result``."""

    def __init__(self) -> None:
        self.result: Dict[str, Any] = {"stages": {}, "warnings": [], "costs": []}

    def has(self, name: str) -> bool:
        return name in self.result["stages"]

    def stored(self, name: str) -> Any:
        return self.result["stages"][name]

    def put(self, name: str, value: Any) -> None:
        self.result["stages"][name] = value

    def guard(self, engine: str) -> None:
        pass

    def save(self) -> None:
        pass

    def recorded(self, name: str) -> bool:
        return True

    def ok(self, stage: str, engine: str, healthy: bool = True, **extra: Any) -> None:
        pass


class Tracked(Attempt):
    """An attempt on a ledger unit: every step is saved."""

    def __init__(self, ledger: Ledger, unit: Unit, digest: str) -> None:
        super().__init__()
        self.ledger, self.unit = ledger, unit
        self.result.update(skill_digest=digest)
        self.result.update(ledger.load(unit.id, "result") or {})

    def guard(self, engine: str) -> None:
        due = self.ledger.probe_at(engine)
        if due is not None and self.ledger.clock() < due:
            raise _Blocked(engine)

    def save(self) -> None:
        self.ledger.save(self.unit.id, "result", self.result)

    def recorded(self, name: str) -> bool:
        return name in self.unit.stages

    def ok(self, stage: str, engine: str, healthy: bool = True, **extra: Any) -> None:
        self.ledger.append("OK", unit=self.unit.id, ref=self.unit.ref, stage=stage, engine=engine,
                           healthy=healthy, **extra)


@dataclass
class Ran:
    """What running one stage gave: the value to store, and how to record it."""

    value: Any
    engine: str
    healthy: bool = True
    extra: Dict[str, Any] = field(default_factory=dict)  # more fields of the OK record
    checkpoint: str = ""  # reached once the value is saved


@dataclass
class Prepared:
    """One attempt, ready to run."""

    digest: str
    replay: Callable[[], bool]  # whether only the write is left: a changed skill does not rerun it
    run: Callable[[], Dict[str, Any]]  # -> {outcome, reason?, memories?}
    base: Dict[str, Any]  # what a failure is reported with


class Executor:
    """Scheduling and the stage walk. A subclass says what a unit's attempt is (``_prepare``) and how
    a stage runs (``_run_stage``, ``_engine_name``)."""

    ledger: Ledger
    clock: Callable[[], float]
    max_attempts: Optional[int]
    ordered = False

    # -- what a subclass says ------------------------------------------------------------------

    def _prepare(self, unit: Unit) -> Optional[Prepared]:
        """None if the unit was settled without an attempt."""
        raise NotImplementedError

    def _engine_name(self, stage: str) -> str:
        """The engine the circuit counts for a stage."""
        raise NotImplementedError

    def _run_stage(self, stage: Stage, values: Mapping[str, Any], attempt: Attempt) -> Ran:
        raise NotImplementedError

    def _view(self, stage: Stage, stored: Any) -> Any:
        """A saved value as conditions read it."""
        return stored

    def _backfill(self, stage: Stage, stored: Any) -> Optional[Ran]:
        """How to record a value that was saved just before a crash; None: there is nothing to record."""
        return Ran(stored, self._engine_name(stage.name), healthy=False)

    def _checkpoint(self, name: str) -> None:
        """A point a crash may happen at; tests override it."""

    def _failed(self, base: Dict[str, Any], stage: str, err: BaseException,
                cost: Optional[float] = None) -> None:
        log.warning("pipeline: %s failed: %s", stage, err)

    # -- the walk ------------------------------------------------------------------------------

    def _test(self, stage: Stage, text: str, names: Sequence[str], values: Mapping[str, Any]) -> bool:
        try:
            return parse_condition(text, names).evaluate(values, strict=True)
        except Exception as e:  # noqa: BLE001 - values the condition cannot compare: a bad answer
            raise StageError(stage.name, self._engine_name(stage.name), "output", e, answered=False) from e

    def _walk(self, stages: Sequence[Stage], attempt: Attempt,
              source: Any = None) -> Tuple[Optional[Stage], Dict[str, Any]]:
        """(the stage whose ``stop_if`` ended the unit, or None; the outputs by stage). Conditions read
        the outputs and ``source``."""
        values: Dict[str, Any] = {}
        earlier: Tuple[str, ...] = ()
        for stage in stages:
            name = stage.name
            passed = False
            if attempt.has(name):
                stored = attempt.stored(name)
                passed = stored is None
                if not attempt.recorded(name):  # a crash between saving a step and recording it
                    ran = self._backfill(stage, stored)
                    if ran is not None:
                        attempt.ok(name, ran.engine, healthy=False, **ran.extra)
            elif stage.when is not None and not self._test(
                    stage, stage.when, ("source", *earlier), {**values, "source": source}):
                stored, passed = None, True
                attempt.put(name, None)
                attempt.save()
                self._checkpoint(f"{name}_saved")
                attempt.ok(name, self._engine_name(name), healthy=False, passed=True)
            else:
                attempt.guard(self._engine_name(name))
                ran = self._run_stage(stage, values, attempt)
                stored = ran.value
                attempt.put(name, stored)
                attempt.save()
                self._checkpoint(ran.checkpoint or f"{name}_saved")
                attempt.ok(name, ran.engine, healthy=ran.healthy, **ran.extra)
            values[name] = None if passed else self._view(stage, stored)
            earlier += (name,)
            if not passed and stage.stop_if is not None and self._test(
                    stage, stage.stop_if, ("source", *earlier), {**values, "source": source}):
                return stage, values
        return None, values

    @staticmethod
    def _stopped(stage: Stage, output: Any) -> Dict[str, Any]:
        reason = output.get("reason") if isinstance(output, Mapping) else None
        return {"outcome": "skipped" if stage.kind == "hook" else "dropped",
                "reason": str(reason) if reason else stage.name}

    def _ask(self, attempt: Attempt, stage: str, engine: Any, call: Callable[[], Any]) -> Any:
        """``call`` one stage's model. What the call cost, if the engine says, is saved, failed or not."""
        priced = hasattr(engine, "last_cost")
        if priced:
            engine.last_cost = None  # not the previous call's
        error: Optional[Tuple[str, Exception]] = None
        answered = True
        try:
            out = call()
        except LimitError as e:
            error, answered = ("output", e), e.answered  # counted
        except EngineError as e:
            error = ("engine", e)
        except Exception as e:  # noqa: BLE001 - an unreadable answer, or anything unexpected
            error = ("output", e)
        cost = engine.last_cost if priced else None
        if cost is not None:
            attempt.result.setdefault("costs", []).append({"stage": stage, "engine": engine.name, "cost_usd": cost})
            attempt.save()
        if error:
            raise StageError(stage, engine.name, error[0], error[1], cost, answered=answered,
                             timed_out=not answered) from error[1]
        return out

    # -- scheduling ----------------------------------------------------------------------------

    def _open_units(self, allowed: Callable[[Unit], bool]) -> List[Unit]:
        """The unfinished units that may be tried, in order. Ordered: the first of each stream only."""
        units = sorted((u for u in self.ledger.units.values() if u.state is None), key=lambda u: (u.ref, u.number))
        if self.ordered:
            first: Dict[str, Unit] = {}
            for u in units:
                first.setdefault(u.stream, u)
            units = list(first.values())
        return [u for u in units if allowed(u)]

    def _engine_of(self, unit: Unit) -> Optional[str]:
        stage = self.ledger.next_stage(unit)
        return None if stage is None else self._engine_name(stage)

    def _pick(self, allowed: Callable[[Unit], bool]) -> Optional[Unit]:
        now = self.clock()
        open_units = self._open_units(allowed)
        # Only the engines in use count: the streak of a replaced gate or writer is never answered.
        in_use = {self._engine_name(s) for s in self.ledger.stage_names()}
        broken = set(self.ledger.open_engines()) & in_use
        if not broken:
            return next((u for u in open_units if u.next_at <= now), None)
        # A circuit is open: finish what needs no broken engine, and probe.
        for u in open_units:
            if u.last_try and u.next_at <= now and self._engine_of(u) not in broken:
                return u
        for engine in sorted(broken):
            if now < self.ledger.probe_at(engine):
                continue
            # a unit that failed without an answer also waits out its own backoff: no engine delay covers it
            waiting = [u for u in open_units if self._engine_of(u) == engine
                       and not (u.unheard and u.next_at > now)]
            new = next((u for u in open_units if not u.last_try and u.next_at <= now
                        and self._engine_of(u) not in broken - {engine}), None)
            # Once every tried unit has probed and the circuit is still open, the fault may be theirs:
            # a new unit probes. Also when nothing waits for the engine (its units settled another way).
            opened = self.ledger.opened_at(engine)
            if new is not None and all(u.last_try > opened for u in waiting if u.last_try):
                return new
            if waiting:  # the least recently tried: a unit that breaks the engine must not hold it open
                return min(waiting, key=lambda u: (not u.last_try, u.last_try, u.ref))
        return None

    def _finish(self, unit: Unit, state: str, reason: Optional[str] = None,
                memory_ids: Optional[List[str]] = None) -> None:
        self.ledger.append("STATE", unit=unit.id, ref=unit.ref, turn_id=unit.turn_id, state=state,
                           reason=reason, memory_ids=memory_ids or [], project=unit.project)
        self._checkpoint("state_saved")

    def _execute(self, unit: Unit) -> bool:
        """One attempt at a unit (the caller holds the lock). False if a circuit stopped it."""
        ledger, key = self.ledger, {"unit": unit.id, "ref": unit.ref}
        ready = self._prepare(unit)
        if ready is None:
            return True
        if unit.digest not in (None, ready.digest) and not ready.replay():
            ledger.requeue(unit.id)  # a changed skill: from the first stage again, attempts reset
        ledger.append("TRY", **key, digest=ready.digest)
        if unit.attempts >= self.max_attempts:
            self._finish(unit, "dead", "attempts")
            return True
        try:
            res = ready.run()
        except _Blocked:
            return False
        except StageError as e:
            self._retry_later(unit, ready.base, e)
            return True
        except Exception as e:  # noqa: BLE001 - one bad unit must not stop the pipeline
            log.exception("pipeline: unit %s at %s failed", unit.id, unit.ref)
            self._retry_later(unit, ready.base, StageError("pipeline", None, "output", e))
            return True
        log.info("pipeline %s: %s%s", unit.turn_id or unit.id, res["outcome"],
                 f" ({res.get('reason')})" if res.get("reason") else "")
        if res["outcome"] in _STOPPED:
            self._finish(unit, res["outcome"], res.get("reason"))
        else:
            self._finish(unit, "done", res["outcome"], [m["id"] for m in res.get("memories", [])])
        return True

    def _retry_later(self, unit: Unit, base: Dict[str, Any], err: StageError) -> None:
        self._failed(base, err.stage, err.error, err.cost)
        self.ledger.append("FAIL", unit=unit.id, ref=unit.ref, stage=err.stage, engine=err.engine, kind=err.kind,
                           error=str(err)[:1000], next_at=self.clock() + self.ledger.delay(unit.fails + 1),
                           **({} if err.answered else {"answered": False}),
                           **({"timed_out": True} if err.timed_out else {}))
        if unit.attempts >= self.max_attempts:
            self._finish(unit, "dead", "attempts")

    def requeue(self, unit_id: str) -> None:
        """Run a unit (e.g. a dead one) again. KeyError for an unknown id."""
        self.ledger.refresh()
        if unit_id not in self.ledger.units:
            raise KeyError(unit_id)
        with self.ledger.lock():
            self.ledger.requeue(unit_id)


# -- declared stages ---------------------------------------------------------------------------

def _describe(f: PipelineField, indent: str = "") -> List[str]:
    kind = "object" if f.leaf is None else f.leaf.type
    notes = [f"list of {kind}" if f.multi else kind]
    if f.leaf is not None and f.leaf.options:
        notes.append("one of " + " | ".join(f.leaf.options))
    if f.max_items is not None:
        notes.append(f"at most {f.max_items}")
    if f.one_of:
        notes.append(f"taken from {f.one_of}")
    notes.append("required" if f.required else "optional")
    lines = [f"{indent}- {f.name}: {', '.join(notes)}"]
    for sub in f.fields:
        lines += _describe(sub, indent + "  ")
    return lines


def output_format(form: PipelineForm) -> str:
    """How to answer, as the form declares it."""
    lines = ["Answer with one JSON object and nothing else. Its fields:"]
    for f in form.outputs:
        lines += _describe(f)
    return "\n".join(lines)


def _lookup(path: str, source: Any, values: Mapping[str, Any]) -> Any:
    name, _, key = path.partition(".")
    value = source if name == "source" else values.get(name)
    if key:
        return value.get(key) if isinstance(value, Mapping) else None
    return value


def _section(name: str, value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=1, default=str)
    return xml_section(name, text, untrusted=True)


class StagedPipeline(Executor):
    """A general skill's stages over submitted units. A unit's ``source`` is a JSON object; engines are
    built from the stages' specs unless given in ``engines`` (stage name -> engine). An agent stage
    gets a ``ReadOnlyAgentEngine`` for each unit: its ``cwd`` names the checkout to read, a root of
    the registered project or a task worktree below one, and the source names the ``project`` and
    ``task`` of its board. Credentials are blanked in every output and error before it is saved."""

    def __init__(self, name: str, *, home: Union[str, Path], engines: Optional[Mapping[str, LLMEngine]] = None,
                 sink: Any = None, embedder: Any = None, consumer: str = "pipeline",
                 clock: Callable[[], float] = time.time, max_tokens: int = 1500,
                 script_timeout: float = TIMEOUT, max_output: int = MAX_OUTPUT,
                 popen: Callable[..., subprocess.Popen] = subprocess.Popen):
        self.name, self.home, self.clock = name, Path(home), clock
        self.popen = popen  # starts the runs of agent stages
        self._given = dict(engines or {})
        self._built: Dict[str, LLMEngine] = {}  # engine spec -> engine
        self.max_tokens, self.script_timeout, self.max_output = max_tokens, script_timeout, max_output
        state = self.home / "pipelines-state" / name / consumer
        self.skill = self._load()
        self.max_attempts = self.skill.max_attempts
        if sink is None:
            try:
                sink = build_sink(self.skill.config["sink"]["kind"], home=self.home, path=state / "output.jsonl",
                                  embedder=embedder)
            except ValueError as e:
                raise SkillError(str(e)) from e
        self.sink = sink
        self.ledger = Ledger(state, clock=clock, backoff=self.skill.backoff,
                             stages=lambda: [s.name for s in self.skill.stages])

    def _load(self) -> Skill:
        """The skill as it is now; SkillError if this executor cannot run it."""
        skill = load_skill(self.name, home=self.home)
        if skill.form is not None:
            raise SkillError(f"pipeline skill {skill.path}: declares no stages")
        self.ordered = bool(skill.config.get("ordered"))
        return skill

    def _engine(self, stage: Stage) -> LLMEngine:
        if stage.name in self._given:
            return self._given[stage.name]
        if stage.engine not in self._built:
            more = {"popen": self.popen} if stage.engine.startswith("claude:") else {}
            self._built[stage.engine] = engine_from_spec(stage.engine, **more)
        return self._built[stage.engine]

    def _agent(self, stage: Stage, values: Mapping[str, Any]) -> LLMEngine:
        """The read-only agent of this unit; a source that does not say what to read is a bad unit."""
        context = {k: self._source.get(k) for k in ("project", "task")}
        try:
            bad = [k for k, v in context.items() if not isinstance(v, str) or not v]
            if bad:
                raise ValueError(f"an agent stage needs source.{', source.'.join(bad)}")
            checkout = self._checkout(stage.cwd, context["project"], values)
        except (ValueError, OSError, RuntimeError) as e:  # RuntimeError: a loop of links
            raise StageError(stage.name, stage.engine, "output", e, answered=False) from e
        return ReadOnlyAgentEngine(stage.engine.partition(":")[2], home=str(self.home), popen=self.popen,
                                   checkout=checkout, max_turns=stage.max_turns, timeout=stage.timeout, **context)

    def _checkout(self, ref: str, project: str, values: Mapping[str, Any]) -> str:
        """The directory ``ref`` names, links resolved: a root of ``project`` or ``<root>/.worktrees/t<n>``."""
        given = _lookup(ref, self._source, values)
        if not (isinstance(given, str) and Path(given).is_absolute() and Path(given).is_dir()):
            raise ValueError(f"an agent stage needs {ref}: an absolute path of a directory, got {given!r}")
        path = Path(given).resolve()
        for root in (Path(r).expanduser().resolve() for r in load_project(self.home, project).roots):
            if path == root or (path.parent == root / WORKTREES_DIR and TASK_DIR_RE.match(path.name)):
                return str(path)
        raise ValueError(f"{ref}: {str(path)!r} is not a root of project {project!r} or a task worktree below one")

    def _engine_name(self, stage: str) -> str:
        found = next((s for s in self.skill.stages if s.name == stage), None)
        if found is None or found.kind == "hook":
            return stage
        if found.kind == "agent" and stage not in self._given:
            return found.engine  # its engine is built per unit and has this name
        return self._engine(found).name

    # -- units ---------------------------------------------------------------------------------

    def submit(self, stream: str, source: Mapping[str, Any], *, window: Optional[Tuple[int, int]] = None,
               trigger_key: Optional[str] = None, disjoint: bool = False) -> Optional[str]:
        """Seal a unit of ``stream``: the window ``[from, to]``, or a ``trigger_key``. Its id; None if
        the stream already has that window or key, or, ``disjoint``, a window reaching ``from``."""
        if (window is None) == (trigger_key is None):
            raise ValueError("a unit has a window or a trigger_key")
        what = trigger_key if window is None else f"{window[0]}-{window[1]}"
        kind = "k" if window is None else "w"
        uid = kind + hashlib.sha256(json.dumps([stream, what]).encode()).hexdigest()[:20]
        with self.ledger.lock():
            if uid in self.ledger.units or (disjoint and window is not None and any(
                    u.window is not None and u.window[1] >= window[0] for u in self.ledger.stream_units(stream))):
                return None
            if window is None:  # ordered after the windows sealed so far
                ref = max((u.ref for u in self.ledger.stream_units(stream)), default=0)
                where: Dict[str, Any] = {"trigger_key": trigger_key}
            else:
                ref, where = window[1], {"window": list(window)}
            self.ledger.discard_result(uid)
            self.ledger.save(uid, "input", {"source": dict(source)})
            self._checkpoint("input_saved")
            self.ledger.append("SEAL", unit=uid, ref=ref, stream=stream, **where)
            self._checkpoint("sealed")
        return uid

    def run(self, stop: Optional[threading.Event] = None, limit: Optional[int] = None,
            only: Optional[Callable[[Unit], bool]] = None) -> int:
        """Attempt the units that are ready now (``only``: those it accepts), one at a time; how many
        attempts were made. Units waiting out a backoff do not keep it running."""
        done = 0
        while (stop is None or not stop.is_set()) and (limit is None or done < limit):
            self.skill = self._load()
            with self.ledger.lock(stop) as locked:
                if not locked:
                    break
                unit = self._pick(only or (lambda u: True))
                if unit is None or not self._execute(unit):
                    break
            done += 1
        return done

    def summary(self) -> Dict[str, Any]:
        return self.ledger.summary()

    # -- one attempt ---------------------------------------------------------------------------

    def _prepare(self, unit: Unit) -> Optional[Prepared]:
        skill = self.skill = self._load()  # before TRY: a broken skill counts against no unit

        def replay() -> bool:
            return bool((self.ledger.load(unit.id, "result") or {}).get("complete"))

        def run() -> Dict[str, Any]:
            source = self.ledger.load(unit.id, "input")["source"]
            missing = self.ledger.missing(unit) if self.ordered else []
            if missing:
                source = {**source, "missing": [list(w) for w in missing]}
            attempt = Tracked(self.ledger, unit, skill.digest[:16])
            if not attempt.result.get("complete"):
                self._source, self._unit = source, unit
                stage, values = self._walk(skill.stages, attempt, source)
                if stage is not None:
                    return self._stopped(stage, values[stage.name])
                attempt.result["complete"] = True
                attempt.save()
            return self._deliver(skill, unit, source, attempt.result["stages"])

        return Prepared(skill.digest[:16], replay, run, {})

    def _deliver(self, skill: Skill, unit: Unit, source: Mapping[str, Any],
                 outputs: Mapping[str, Any]) -> Dict[str, Any]:
        # the file keeps no order of its keys, the skill does
        output = next((outputs[s.name] for s in reversed(skill.stages) if outputs.get(s.name) is not None), None)
        record = {"id": unit.id, "pipeline": self.name, "stream": unit.stream,
                  **({"trigger_key": unit.trigger_key} if unit.window is None else {"window": list(unit.window)}),
                  "stages": dict(outputs), "output": output, "source": source}
        try:
            ids = self.sink.deliver(record)
        except Exception as e:  # noqa: BLE001
            raise StageError("sink", None, "sink", e) from e
        self._checkpoint("sink_written")
        return {"outcome": "written", "memories": [{"id": i} for i in ids]}

    def _run_stage(self, stage: Stage, values: Mapping[str, Any], attempt: Attempt) -> Ran:
        if stage.kind == "hook":
            value = self._redacted(self._hook(stage, values))
            self._checkpoint(f"{stage.name}_returned")
            return Ran(value, stage.name)
        engine = self._agent(stage, values) if stage.kind == "agent" and stage.name not in self._given \
            else self._engine(stage)
        inputs: Dict[str, Any] = {}
        sections = []
        for f in stage.form.inputs:
            value = _lookup(f.source or "source", self._source, values)
            if value is None:
                if f.required:
                    raise StageError(stage.name, engine.name, "output", ValueError(f"input {f.name!r} is missing"),
                                     answered=False)
                continue
            inputs[f.name] = value
            sections.append(_section(f.name, value))
        if self._source.get("missing"):
            sections.append(_section("missing_ranges", self._source["missing"]))
        system = f"{stage.prompt.rstrip()}\n\n{output_format(stage.form)}"
        prompt = "\n\n".join(sections)

        def call() -> Tuple[Dict[str, Any], List[str]]:
            text = engine.complete(system, prompt, max_tokens=self.max_tokens)
            return stage.form.check_output(parse_json(text), inputs)

        value, warnings = self._redacted(list(self._ask(attempt, stage.name, engine, call)))
        self._checkpoint(f"{stage.name}_returned")
        attempt.result["warnings"].extend(warnings)
        return Ran(value, engine.name)

    def _redacted(self, value: Any) -> Any:
        with env_secrets(self.home):
            return redact_value(value)

    def _retry_later(self, unit: Unit, base: Dict[str, Any], err: StageError) -> None:
        """An error may quote a model or a script: redacted before it is saved or logged."""
        with env_secrets(self.home):
            clean = RuntimeError(_redact(str(err.error)))
        super()._retry_later(unit, base, StageError(err.stage, err.engine, err.kind, clean, err.cost,
                                                    answered=err.answered, timed_out=err.timed_out))

    def _hook(self, stage: Stage, values: Mapping[str, Any]) -> Dict[str, Any]:
        args = dict(stage.args or {})
        try:
            if stage.script is None:
                builtin = get_builtin(stage.run[len("builtin:"):])
                args = {**{k: p["default"] for k, p in builtin.params.items() if "default" in p}, **args}
            data = {"source": self._source, "stages": dict(values), "with": args}
            if stage.script is not None:
                return run_script(stage.script, self.skill.path, data, timeout=self.script_timeout,
                                  max_output=self.max_output)
            env = SinkHookEnv(self.home, self.name, self._unit.stream, self._unit.id, self.clock, self.sink)
            answer = builtin(json.loads(json.dumps(data, default=str)), env)  # as a script would read it
            if not isinstance(answer, dict):
                raise ValueError(f"{stage.run} did not answer with an object")
            return json.loads(json.dumps(answer))
        except EngineError as e:
            raise StageError(stage.name, stage.name, "engine", e) from e
        except Exception as e:  # noqa: BLE001
            raise StageError(stage.name, stage.name, "output", e) from e


__all__ = ["Attempt", "Executor", "Prepared", "Ran", "StageError", "StagedPipeline", "Tracked", "output_format"]
