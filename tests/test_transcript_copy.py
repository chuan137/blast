"""The transcript copy of an isolated run (agents/runner.py): the sessions an isolated Codex or Claude
run wrote, copied out of its scratch before the scratch is removed.

Every run goes through ``agent_runner.run``. The isolated launch is the real one (scratch, gateways,
environment) with a fake SRT that enforces nothing, as in test_isolation.py; the process is a fake that
``popen`` starts in place of the sandboxed command. The copy is the only thing that is real here. All
transcript text and credentials are synthetic.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fakes import TEST_PROJECT, role_spec
from test_isolation import (CLAUDE_MODEL, OAUTH, Review, claude_explorer, codex_exec, darwin, fake_claude,
                            unsandboxed_srt)

from blast.agents import EXPLORER, REVIEWER
from blast.agents import runner as agent_runner
from blast.agents.prompting import ITEM_KIND
from blast.agents.roles import role_env
from blast.agents.runner import RoleSpec, RunAssignment

pytestmark = darwin

TID = "t44"
CODEX_MODEL = "codex:gpt-6.2-sol"
DAY = 24 * 60 * 60

# Synthetic rollouts: the bytes are what the copy must reproduce. The second one has no final newline.
CODEX_A = ('{"type":"session_meta","payload":{"id":"th-a"}}\n'
           '{"type":"event_msg","payload":{"type":"task_started","turn_id":"tu-1"}}\n').encode()
CODEX_B = '{"type":"event_msg","payload":{"type":"task_complete","turn_id":"tu-1","text":"naïve ✓"}}'.encode()
CLAUDE_A = b'{"type":"user","sessionId":"s-claude","message":{"role":"user","content":"synthetic"}}\n'

CODEX_RESULT = '{"type":"turn.completed","usage":{}}'
CLAUDE_RESULT = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done",
                            "session_id": "s-claude", "usage": {}})
# behaviour -> (what the fake process does after its files are written, whether the run should succeed)
BEHAVIOURS = {
    "ok": ("print(RESULT, flush=True)", True),
    "nonzero": ("sys.exit(3)", False),
    "timeout": ("time.sleep(60)", False),
    "terminated": ("import signal; os.kill(os.getpid(), signal.SIGTERM)", False),
}


def plant_codex(codex_home: Path, outside: Path) -> dict:
    """What a Codex run leaves in its CODEX_HOME: rollouts, a login, config, rules, and links out."""
    sessions = codex_home / "sessions" / "2027" / "01" / "15"
    sessions.mkdir(parents=True)
    (sessions / "rollout-a.jsonl").write_bytes(CODEX_A)
    (sessions / "rollout-b.jsonl").write_bytes(CODEX_B)
    (codex_home / "auth.json").write_text('{"synthetic": "login"}')
    (codex_home / "config.toml").write_text("model = 'synthetic'\n")
    (codex_home / "rules").mkdir(exist_ok=True)  # the runtime generates its rules here already
    (codex_home / "rules" / "default.rules").write_text("# synthetic rule\n")
    (codex_home / "linked-auth.json").symlink_to(outside / "auth.json")
    (sessions / "linked.jsonl").symlink_to(outside / "rollout.jsonl")
    (sessions / "external").symlink_to(outside / "sessions", target_is_directory=True)
    return {"rollouts": {"2027/01/15/rollout-a.jsonl": CODEX_A, "2027/01/15/rollout-b.jsonl": CODEX_B},
            "sessions": "sessions"}


def plant_claude(home: Path, outside: Path) -> dict:
    """What an isolated Claude run leaves in its HOME: a transcript, credentials, and a link out."""
    projects = home / ".claude" / "projects" / "-synthetic"
    projects.mkdir(parents=True)
    (projects / "s-claude.jsonl").write_bytes(CLAUDE_A)
    (home / ".claude" / ".credentials.json").write_text('{"synthetic": "oauth"}')
    (home / ".claude" / "settings.json").write_text("{}")
    (projects / "linked.jsonl").symlink_to(outside / "rollout.jsonl")
    return {"rollouts": {"-synthetic/s-claude.jsonl": CLAUDE_A}, "sessions": "projects"}


def plant_outside(outside: Path) -> None:
    (outside / "sessions").mkdir(parents=True)
    (outside / "sessions" / "outside.jsonl").write_text("outside\n")
    (outside / "auth.json").write_text('{"synthetic": "outside login"}')
    (outside / "rollout.jsonl").write_text("outside rollout\n")


class Case:
    """One isolated run of ``runtime`` (``codex`` or ``claude``) whose fake process does ``behaviour``."""

    def __init__(self, tmp_path, monkeypatch, runtime, *, behaviour="ok", timeout=60, capture=None,
                 isolation="srt", home_name="board"):
        self.runtime, self.behaviour, self.capture, self.isolation = runtime, behaviour, capture, isolation
        base = tmp_path / home_name
        base.mkdir()
        self.outside = tmp_path / f"outside-{home_name}"
        self.outside.mkdir()
        plant_outside(self.outside)
        if runtime == "codex":
            self.review = Review(base, monkeypatch)
            self.model, self.author, self.role = CODEX_MODEL, "codex-reviewer", REVIEWER
            self.command = codex_exec(CODEX_MODEL)
            self.plant, self.result = plant_codex, CODEX_RESULT
        else:
            self.review = Review(base, monkeypatch, role=EXPLORER)
            claude_explorer(self.review)
            fake_claude(self.review)
            monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
            self.model, self.author, self.role = CLAUDE_MODEL, "claude-explorer", EXPLORER
            self.command = lambda ctx: role_spec(EXPLORER).command(ctx)
            self.plant, self.result = plant_claude, CLAUDE_RESULT
        if isolation == "srt":
            unsandboxed_srt(base, monkeypatch)
        self.timeout = timeout
        self.seen = {}
        self.planted = None

    def popen(self, command, **kw):
        env = kw["env"]
        self.seen.update(env=env, cwd=kw["cwd"])
        home = Path(env["CODEX_HOME"]) if self.runtime == "codex" else Path(env["HOME"])
        self.planted = self.plant(home, self.outside)
        code, _ = BEHAVIOURS[self.behaviour]
        script = f"import os, sys, time\nRESULT = {self.result!r}\n{code}\n"
        return subprocess.Popen([sys.executable, "-c", script], env=env, cwd=kw["cwd"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)

    def run(self):
        env = (lambda ctx: {**role_env(ctx), "BLAST_CAPTURE": self.capture}) if self.capture else role_env
        spec = RoleSpec(self.role, self.author, self.command, env=env, model=self.model, timeout=self.timeout)
        assignment = RunAssignment(TID, str(self.review.repo), {"kind": ITEM_KIND}, item="work", model=self.model,
                                   isolation=self.isolation)
        self.result_ = agent_runner.run(self.review.home, TEST_PROJECT, assignment, spec, popen=self.popen)
        return self.result_

    @property
    def run_id(self):
        return self.review.started["id"]

    @property
    def copy(self) -> Path:
        return self.review.home / "transcripts" / TEST_PROJECT / TID / self.run_id

    @property
    def finished(self) -> dict:
        return next(e for e in reversed(self.review.entries) if e["action"] == "AGENT_FINISHED")

    def transcript_copy(self):
        entry = self.finished
        return entry.get("transcript_copy") or (entry.get("data") or {}).get("transcript_copy")


def assert_copy_missing(case: Case):
    """The copy exists where it should. (Named for the failure it reports: the feature is not built yet.)"""
    assert case.copy.is_dir(), f"no transcript copy at {case.copy}"


# -- 1. the four ends: a copy exists, byte for byte, and the scratch is gone ---------------------------

@pytest.mark.parametrize("runtime", ["codex", "claude"])
@pytest.mark.parametrize("behaviour", list(BEHAVIOURS))
def test_an_isolated_run_leaves_a_byte_identical_copy_and_removes_its_scratch(tmp_path, monkeypatch, runtime,
                                                                             behaviour):
    case = Case(tmp_path, monkeypatch, runtime, behaviour=behaviour, timeout=2 if behaviour == "timeout" else 60)
    result = case.run()
    if BEHAVIOURS[behaviour][1]:
        assert result.get("ok"), result.get("result")
    else:
        assert not result.get("ok"), f"{behaviour} should not be ok: {result}"
    scratch = Path(case.seen["env"]["BLAST_SCRATCH"])
    assert not scratch.exists() and not scratch.parent.exists(), "the temporary directory was not removed"

    assert_copy_missing(case)
    for rel, data in case.planted["rollouts"].items():
        copied = case.copy / case.planted["sessions"] / rel
        assert copied.read_bytes() == data, f"{rel} differs from the run's file"


# -- 2. what is not a session is never copied -----------------------------------------------------------

@pytest.mark.parametrize("runtime", ["codex", "claude"])
def test_logins_config_rules_and_links_out_are_not_copied(tmp_path, monkeypatch, runtime):
    case = Case(tmp_path, monkeypatch, runtime)
    case.run()
    assert_copy_missing(case)
    names = {p.name for p in case.copy.rglob("*")}
    for forbidden in ("auth.json", "linked-auth.json", "config.toml", "default.rules", "rules", "linked.jsonl",
                      ".credentials.json", "settings.json", "external", "outside.jsonl", "rollout.jsonl"):
        assert forbidden not in names, f"{forbidden} was copied"
    assert not any(p.is_symlink() for p in case.copy.rglob("*")), "a link was copied"
    assert not (case.copy / "outside.jsonl").exists()


# -- 3. permissions --------------------------------------------------------------------------------------

@pytest.mark.parametrize("runtime", ["codex", "claude"])
def test_the_copy_is_0700_directories_and_0600_files(tmp_path, monkeypatch, runtime):
    case = Case(tmp_path, monkeypatch, runtime)
    case.run()
    assert_copy_missing(case)
    tree = case.review.home / "transcripts"
    entries = [tree, *tree.rglob("*")]
    dirs = [p for p in entries if p.is_dir()]
    files = [p for p in entries if p.is_file()]
    assert files and dirs
    for d in dirs:
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, f"{d} is {oct(stat.S_IMODE(d.stat().st_mode))}"
    for f in files:
        assert stat.S_IMODE(f.stat().st_mode) == 0o600, f"{f} is {oct(stat.S_IMODE(f.stat().st_mode))}"


# -- 4. a copy that fails changes nothing about the run, and says why -----------------------------------

@pytest.mark.parametrize("runtime", ["codex", "claude"])
def test_a_failing_copy_leaves_the_run_as_it_would_be_and_records_the_error(tmp_path, monkeypatch, runtime):
    plain = Case(tmp_path, monkeypatch, runtime, home_name="plain")
    baseline = plain.run()
    assert_copy_missing(plain)  # the copy that succeeds is the reference for the fields below

    blocked = Case(tmp_path, monkeypatch, runtime, home_name="blocked")
    # The copy's root cannot be created: an OSError where the directory belongs.
    (blocked.review.home / "transcripts").write_text("not a directory")
    failed = blocked.run()

    for key in ("ok", "outcome", "subtype", "result"):
        assert failed.get(key) == baseline.get(key), (key, failed.get(key), baseline.get(key))
    record = blocked.transcript_copy()
    assert record and "error" in record, f"AGENT_FINISHED has no transcript_copy error: {record!r}"


@pytest.mark.parametrize("runtime", ["codex", "claude"])
def test_a_successful_copy_records_its_file_count(tmp_path, monkeypatch, runtime):
    case = Case(tmp_path, monkeypatch, runtime)
    case.run()
    assert_copy_missing(case)
    record = case.transcript_copy()
    assert record and "files" in record and "error" not in record, record
    assert record["files"] == len(case.planted["rollouts"])


# -- 5. BLAST_CAPTURE=off: no copy (a default run of the same kind does copy, so the case means something)

def test_a_run_with_capture_off_is_not_copied(tmp_path, monkeypatch):
    control = Case(tmp_path, monkeypatch, "codex", home_name="control")
    control.run()
    assert_copy_missing(control)

    off = Case(tmp_path, monkeypatch, "codex", capture="off", home_name="off")
    off.run()
    assert not off.copy.exists(), "a capture-off run was copied"


# -- 6. copies older than 30 days go; newer ones stay --------------------------------------------------

def test_copies_older_than_thirty_days_are_removed_and_newer_ones_kept(tmp_path, monkeypatch):
    case = Case(tmp_path, monkeypatch, "codex")
    old, fresh = case.review.home / "transcripts" / TEST_PROJECT / "t1", case.review.home / "transcripts" / TEST_PROJECT / "t2"
    for run_dir, age in ((old / "old-run", 31 * DAY), (fresh / "fresh-run", 1 * DAY)):
        (run_dir / "sessions").mkdir(parents=True)
        (run_dir / "sessions" / "r.jsonl").write_text("kept or not\n")
        when = time.time() - age
        for p in (run_dir / "sessions" / "r.jsonl", run_dir / "sessions", run_dir):
            os.utime(p, (when, when))

    case.run()

    assert not (old / "old-run").exists(), "a 31-day-old copy was not removed"
    assert (fresh / "fresh-run" / "sessions" / "r.jsonl").is_file(), "a 1-day-old copy was removed"
    assert_copy_missing(case)


# -- 7. a run that is not isolated makes no copy (after a control that does copy) ----------------------

def test_a_run_that_is_not_isolated_makes_no_copy(tmp_path, monkeypatch):
    control = Case(tmp_path, monkeypatch, "codex", home_name="control")
    control.run()
    assert_copy_missing(control)

    trusted = Case(tmp_path, monkeypatch, "codex", isolation=None, home_name="trusted")
    result = trusted.run()
    assert result.get("ok"), result.get("result")
    assert not trusted.copy.exists(), "a run that is not isolated was copied"
    assert not (trusted.review.home / "transcripts").exists()
