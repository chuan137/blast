"""LLM engines: one ``complete(system, prompt) -> text`` interface over several backends.

    claude:<model>                 Claude Code CLI in print mode (``claude -p``), isolated:
                                   no tools, MCP, hooks, settings, skills. Uses your Claude
                                   Code login; model is an alias (haiku, sonnet, opus) or id
    anthropic:<model>              Anthropic Messages API, $ANTHROPIC_API_KEY
    openai:<model>[@<base_url>]    any OpenAI-compatible chat endpoint; default base URL is
                                   Ollama's (http://localhost:11434/v1), $OPENAI_API_KEY if set

``engine_from_spec("claude:haiku")`` builds one. The stage defaults are ``claude:haiku``
(gate) and ``claude:sonnet`` (writer). ``ReadOnlyAgentEngine`` is the ``claude:`` of an agent stage:
it may read one checkout and the board, and write nothing.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Protocol

ANTHROPIC_API = "https://api.anthropic.com"
OLLAMA_API = "http://localhost:11434/v1"
# Set when the caller is itself a Claude Code session; the child must not inherit them.
PARENT_ENV = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT")
ISOLATION = ["--strict-mcp-config", "--setting-sources", "project", "--disable-slash-commands",
             "--no-session-persistence"]


class EngineError(RuntimeError):
    """The model could not be reached or returned no usable answer."""


class LimitError(EngineError):
    """A run used up its turns or its time. Unlike an outage it counts against the unit: the same
    input would be paid for again and again. ``answered``: the model was heard from."""

    def __init__(self, message: str, *, answered: bool):
        super().__init__(message)
        self.answered = answered


class LLMEngine(Protocol):
    name: str

    def complete(self, system: str, prompt: str, *, max_tokens: int = 1024) -> str: ...


def _is_local(url: str) -> bool:
    return bool(re.match(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:|/|$)", url or ""))


class ClaudeCLIEngine:
    """``claude -p`` with every tool and integration off: a plain completion.

    Runs in an empty temporary directory so no project's CLAUDE.md or settings load, and
    with ``--no-session-persistence`` so no transcript is left under ``~/.claude/projects``.
    ``BLAST_RUNNER=server`` marks the child so blast hooks never curate it, and a
    loopback ``ANTHROPIC_BASE_URL`` (a capture proxy) is dropped so the pipeline's own
    calls are not captured and fed back to itself.
    """

    def __init__(self, model: Optional[str] = "haiku", claude_bin: str = "claude", timeout: float = 180.0,
                 popen: Callable[..., subprocess.Popen] = subprocess.Popen):
        self.model = model
        self.claude_bin = claude_bin
        self.timeout = timeout
        self.popen = popen
        self.name = f"claude:{model or 'default'}"
        self.last_cost: float = 0.0

    def command(self, system: str) -> List[str]:
        cmd = [self.claude_bin, "-p", "--output-format", "json", *ISOLATION,
               *self._tool_args(), "--system-prompt", system]
        if self.model:
            cmd += ["--model", self.model]
        return cmd

    def _tool_args(self) -> List[str]:
        return ["--tools", ""]

    def _kill(self, proc: subprocess.Popen) -> None:
        proc.kill()

    def env(self) -> Dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in PARENT_ENV}
        if _is_local(env.get("ANTHROPIC_BASE_URL", "")):
            env.pop("ANTHROPIC_BASE_URL")
        env["BLAST_RUNNER"] = "server"
        return env

    def complete(self, system: str, prompt: str, *, max_tokens: int = 1024) -> str:
        with tempfile.TemporaryDirectory(prefix="blast-llm-") as cwd:
            try:
                proc = self.popen(self.command(system), cwd=cwd, env=self.env(), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                  start_new_session=True)
            except OSError as e:
                raise EngineError(f"cannot start {self.claude_bin}: {e}") from e
            try:
                out, err = proc.communicate(prompt, timeout=self.timeout)
            except subprocess.TimeoutExpired:
                self._kill(proc)
                out, _ = proc.communicate()
                self._timed_out(out)
        try:
            res = json.loads(out or "")
        except ValueError:
            raise EngineError(f"{self.name}: exit {proc.returncode}: {(err or out or '').strip()[-500:]}")
        self.last_cost = float(res.get("total_cost_usd") or 0.0)
        self._check_result(res)
        if res.get("is_error"):
            raise EngineError(f"{self.name}: {res.get('subtype')}: {str(res.get('result'))[-500:]}")
        return str(res.get("result") or "")

    def _timed_out(self, out: str) -> None:
        raise EngineError(f"{self.name}: no answer within {self.timeout:.0f}s")

    def _check_result(self, res: Dict[str, Any]) -> None:
        pass


class ReadOnlyAgentEngine(ClaudeCLIEngine):
    """``claude -p`` with Read, Grep, Glob and the read-only Bash of a Buddy turn (agents/readonly.py).

    The run starts in an empty temporary directory, like the plain completion, and reaches
    ``checkout`` through ``--add-dir``: inside it, ``--setting-sources project`` would load the
    repository's own hooks. It takes no worktree lock. ``project`` and ``task`` are what
    ``blast bb`` reads; the run is marked as a comment turn, so the CLI refuses board writes.
    A run that reaches ``max_turns`` or ``timeout`` (seconds) raises LimitError.
    The imports of blast.agents are made on use: this module is below it.
    """

    def __init__(self, model: Optional[str], *, checkout: str, home: str, project: str, task: str,
                 max_turns: int, timeout: float, claude_bin: str = "claude",
                 popen: Callable[..., subprocess.Popen] = subprocess.Popen):
        if not (max_turns > 0 and timeout > 0):
            raise ValueError("an agent needs positive max_turns and timeout")
        super().__init__(model, claude_bin=claude_bin, timeout=timeout, popen=popen)
        self.max_turns = max_turns
        self.checkout = os.path.abspath(checkout)
        self.home = os.path.abspath(home)
        self.project, self.task = project, task

    def command(self, system: str) -> List[str]:
        note = (f"The checkout to examine is {self.checkout}. Your working directory is an empty scratch "
                f"directory, not the checkout: give Read, Grep and Glob absolute paths under it, and run Git as "
                f"`git -C {shlex.quote(self.checkout)} status|log|show|diff|worktree list|branch`. The board is "
                "read with `blast bb`. You change nothing. Bash runs one read-only command at a time, without "
                "pipes or redirects.")
        return [*super().command(f"{system}\n\n{note}"), "--max-turns", str(self.max_turns)]

    def _timed_out(self, out: str) -> None:
        try:  # the cost, if the CLI got as far as reporting it
            self.last_cost = float(json.loads(out)["total_cost_usd"])
        except (ValueError, KeyError, TypeError):
            self.last_cost = None
        raise LimitError(f"{self.name}: no answer within {self.timeout:.0f}s (timeout)", answered=False)

    def _check_result(self, res: Dict[str, Any]) -> None:
        if res.get("subtype") == "error_max_turns":
            raise LimitError(f"{self.name}: no answer within {self.max_turns} turns (max_turns)", answered=True)

    def _tool_args(self) -> List[str]:
        from ..agents.readonly import ALLOWED, TOOLS, guard_settings

        # --add-dir and --allowed-tools take several values: a flag must follow them
        return ["--add-dir", self.checkout, "--tools", TOOLS, "--allowed-tools", *ALLOWED,
                "--permission-mode", "dontAsk", "--settings", json.dumps(guard_settings())]

    def env(self) -> Dict[str, str]:
        from ..agents.readonly import git_env
        from ..agents.roles import RUN_ENV, _blast_bin_dir
        from ..core.runs import COMMENT, TURN_ENV

        # what would let the run write as the caller's run, write documents, or load the checkout's CLAUDE.md
        drop = {*RUN_ENV, "BLAST_AUTHOR", "BLAST_CLAIM_TOKEN", "BLAST_GATEWAY_SOCKET", "BLAST_GATEWAY_TOKEN",
                "BLAST_BUDDY_CWD", "BLAST_BUDDY_DOC_ROOT", "CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD"}
        env = git_env({k: v for k, v in super().env().items() if k not in drop})
        env.update({"BLAST_HOME": self.home, "BLAST_PROJECT": self.project, "BLAST_TASK": self.task,
                    TURN_ENV: COMMENT})
        bindir = _blast_bin_dir()
        if bindir:
            env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
        return env

    def _kill(self, proc: subprocess.Popen) -> None:
        from ..agents.runner import kill_group

        kill_group(proc)  # its Bash commands too


def _post_json(url: str, body: Dict[str, Any], headers: Dict[str, str], timeout: float) -> Dict[str, Any]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if _is_local(url) \
        else urllib.request.build_opener()
    try:
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        raise EngineError(f"{url}: HTTP {e.code}: {detail}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise EngineError(f"{url}: {e}") from None


class AnthropicEngine:
    """The Messages API directly (``$ANTHROPIC_API_KEY``)."""

    def __init__(self, model: str, api_key: Optional[str] = None, base_url: Optional[str] = None,
                 timeout: float = 120.0):
        if not model:
            raise ValueError("anthropic engine needs a model id, e.g. anthropic:claude-haiku-4-5")
        self.model = model
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        self.base_url = (base_url or os.environ.get("BLAST_LLM_BASE_URL") or ANTHROPIC_API).rstrip("/")
        self.timeout = timeout
        self.name = f"anthropic:{model}"

    def complete(self, system: str, prompt: str, *, max_tokens: int = 1024) -> str:
        if not self.api_key:
            raise EngineError("ANTHROPIC_API_KEY is not set")
        res = _post_json(f"{self.base_url}/v1/messages",
                         {"model": self.model, "max_tokens": max_tokens, "temperature": 0, "system": system,
                          "messages": [{"role": "user", "content": prompt}]},
                         {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"}, self.timeout)
        return "".join(b.get("text", "") for b in res.get("content") or [] if b.get("type") == "text")


class OpenAIEngine:
    """Any OpenAI-compatible ``/chat/completions`` endpoint: Ollama, llama.cpp, vLLM, OpenAI."""

    def __init__(self, model: str, base_url: Optional[str] = None, api_key: Optional[str] = None,
                 timeout: float = 120.0):
        if not model:
            raise ValueError("openai engine needs a model, e.g. openai:qwen2.5:3b")
        self.model = model
        self.base_url = (base_url or OLLAMA_API).rstrip("/")
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY")
        self.timeout = timeout
        self.name = f"openai:{model}@{self.base_url}"

    def complete(self, system: str, prompt: str, *, max_tokens: int = 1024) -> str:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        res = _post_json(f"{self.base_url}/chat/completions",
                         {"model": self.model, "max_tokens": max_tokens, "temperature": 0,
                          "messages": [{"role": "system", "content": system},
                                       {"role": "user", "content": prompt}]},
                         headers, self.timeout)
        try:
            return res["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            raise EngineError(f"{self.name}: unexpected reply {json.dumps(res)[:300]}")


class FunctionEngine:
    """Wrap a plain ``(system, prompt) -> str`` callable (tests, rules, custom backends)."""

    def __init__(self, fn: Callable[[str, str], str], name: str = "function"):
        self.fn = fn
        self.name = name
        self.calls: List[Dict[str, str]] = []

    def complete(self, system: str, prompt: str, *, max_tokens: int = 1024) -> str:
        self.calls.append({"system": system, "prompt": prompt})
        return self.fn(system, prompt)


def engine_from_spec(spec: str, **kwargs: Any) -> LLMEngine:
    """``claude:haiku``, ``anthropic:claude-haiku-4-5``, ``openai:qwen2.5:3b@http://host:11434/v1``."""
    kind, _, rest = (spec or "").partition(":")
    kind = kind.strip().lower()
    if kind == "claude":
        return ClaudeCLIEngine(model=rest or None, **kwargs)
    if kind == "anthropic":
        return AnthropicEngine(model=rest, **kwargs)
    if kind == "openai":
        model, _, base = rest.partition("@")
        return OpenAIEngine(model=model, base_url=base or None, **kwargs)
    raise ValueError(f"unknown engine {spec!r}: use claude:<model>, anthropic:<model> or "
                     f"openai:<model>[@<base_url>]")


def parse_json(text: str) -> Any:
    """The first JSON object or array in a model's answer (code fences and prose around it
    are tolerated). Raises ValueError when there is none."""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.I).strip()
    try:
        return json.loads(t)
    except ValueError:
        pass
    dec = json.JSONDecoder()
    for i, ch in enumerate(t):
        if ch in "{[":
            try:
                return dec.raw_decode(t[i:])[0]
            except ValueError:
                continue
    raise ValueError(f"no JSON in model answer: {t[:200]!r}")


def timed(engine: LLMEngine, system: str, prompt: str, max_tokens: int) -> "tuple[str, float]":
    t0 = time.perf_counter()
    out = engine.complete(system, prompt, max_tokens=max_tokens)
    return out, round(time.perf_counter() - t0, 3)


__all__ = ["AnthropicEngine", "ClaudeCLIEngine", "EngineError", "FunctionEngine", "LLMEngine", "LimitError", "OpenAIEngine",
           "ReadOnlyAgentEngine", "engine_from_spec", "parse_json"]
