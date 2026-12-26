"""P2 red: extra read-only paths granted to an SRT run (``reads`` in a profile, ``sandbox.reads`` in the project).

Behaviour pinned here (spec P2, refs/t197/srt-grants-spec.md):

- unit: the profile field ``reads`` is optional, unknown fields still fail, and a declared class reaches the
  ``PermissionSnapshot`` (narrowing only);
- launch: a class declared on both sides puts the granted path and its git directories in ``allowRead`` and
  ``denyWrite``; a class declared on one side only refuses to start and says which side and which class;
  a granted path that overlaps BLAST_HOME, the user home, a login file or the Keychain, or that does not exist,
  is refused; the prompt tells the run about the extra read-only path;
- feature: ``blast set --sandbox-read CLASS=PATH`` / ``--unset-sandbox-read CLASS`` write and clear
  ``sandbox.reads`` in project.json and are refused in an item run;
- integration (``BLAST_TEST_SRT``): under real SRT the granted path reads, and a write there is
  ``Operation not permitted``.

Every launch here is offline: a fake ``srt`` that enforces nothing, or the real one for the integration row.
Red today: the profile field is not parsed, no grant reaches the SRT settings, and ``blast set`` has no
``--sandbox-read`` flag.
"""
from __future__ import annotations

import errno
import functools
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fakes import TEST_PROJECT, FakeEmbedder
from test_isolation import (CLAUDE_MODEL, OAUTH, Review, claude_explorer, claude_run, darwin, fake_claude,
                            needs_srt, unsandboxed_srt)

from blast.agents import EXPLORER, isolation
from blast.agents import runner as agent_runner
from blast.agents.isolation import _git_dirs
from blast.agents.runtimes import ClaudeRuntime
from blast.cli import main
from blast.setup.fleet import load_project_fleet
from blast.setup.projects import PROJECT_FILE, init_project, load_project
from blast.policy.config import PolicyError, _read_profile
from policy_helpers import run_policy

pytestmark = pytest.mark.unit

BASE_PROFILE = ("workspace: ro\nscratch: true\nshell: true\nnetwork: null\n"
                "board_ops: [report, ask, yield, show, context, ref, refs, diff, ls]\n")
PROFILE_NAME = "upstream-reader"
ROLE = (f"schema: role.blast/v1\nname: {EXPLORER}\nprofile: {PROFILE_NAME}\n"
        f"models: [haiku, sonnet, opus, {CLAUDE_MODEL}]\nisolation: srt\n")


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# -- unit: the profile field -----------------------------------------------------------------------

@pytest.mark.parametrize("extra, reads", [
    ("", ()),                              # 1a: no reads key is still a legal profile
    ("reads: [upstream]\n", ("upstream",)),  # 1c: a declared class is parsed
], ids=["no reads", "reads upstream"])
def test_profile_reads_is_optional_and_parsed(tmp_path, extra, reads):
    profile = _read_profile(write(tmp_path / "profiles" / f"{PROFILE_NAME}.yaml", BASE_PROFILE + extra))
    assert profile.reads == reads, profile


def test_profile_still_refuses_an_unknown_field(tmp_path):
    text = BASE_PROFILE + "reads: [upstream]\nbogus: 1\n"  # 1b
    with pytest.raises(PolicyError, match="bogus"):
        _read_profile(write(tmp_path / "profiles" / f"{PROFILE_NAME}.yaml", text))


def project_with_profile(tmp_path, profile_extra, role_text=ROLE):
    """A project whose ``.blast`` declares the profile and the explorer role that uses it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    write(repo / ".blast" / "profiles" / f"{PROFILE_NAME}.yaml", BASE_PROFILE + profile_extra)
    write(repo / ".blast" / "roles" / EXPLORER / "role.yaml", role_text)
    init_project(tmp_path / "home", "app", roots=[str(repo)])
    return load_project_fleet(tmp_path / "home", "app").roles[EXPLORER]


@pytest.mark.parametrize("profile_extra, reads", [
    ("reads: [upstream]\n", ("upstream",)),
    ("", ()),
], ids=["declared", "not declared"])
def test_the_snapshot_carries_the_declared_reads(tmp_path, profile_extra, reads):
    role = project_with_profile(tmp_path, profile_extra)
    policy = run_policy(role, "normal", runtime="claude", isolated=True)
    assert policy.reads == reads, policy.reads  # 1c: parsed into PermissionSnapshot


def test_an_inline_sandbox_cannot_widen_reads(tmp_path):
    # 1d (narrowing only): a role may not add a read class its profile does not declare.
    from blast.setup.fleet import FleetError
    role_text = ROLE.replace("isolation: srt", "isolation: srt\nsandbox:\n  reads: [upstream]\n")
    with pytest.raises(FleetError):
        project_with_profile(tmp_path, "", role_text=role_text)


# -- launch: the grant reaches the SRT settings, and only then ----------------------------------------

def grant(home: Path, reads) -> None:
    """Write the project's ``sandbox.reads`` as ``blast set`` will: project.json, never agent-writable."""
    path = load_project(home, TEST_PROJECT).dir / PROJECT_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    if reads is not None:
        data["sandbox"] = {"reads": {"upstream": [str(p) for p in reads]}}
    path.write_text(json.dumps(data), encoding="utf-8")


def explorer_on_claude(review, profile_extra):
    """The explorer on Claude under SRT, its project profile declaring ``profile_extra``."""
    write(review.repo / ".blast" / "profiles" / f"{PROFILE_NAME}.yaml", BASE_PROFILE + profile_extra)
    write(review.repo / ".blast" / "roles" / EXPLORER / "role.yaml", ROLE)
    fake_claude(review)


def launch(review, monkeypatch, tmp_path, command=None):
    """Launch under the fake SRT; return the run result and what would have been handed to SRT."""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    unsandboxed_srt(tmp_path, monkeypatch)
    seen = {}

    def popen(cmd, **kw):
        seen.update(command=cmd, env=kw.get("env", {}),
                    config=json.loads(Path(cmd[3]).read_text(encoding="utf-8")),
                    pylib_dirs={k: Path(v).is_dir() for k, v in kw.get("env", {}).items() if k in ("PYTHONPATH", "BLAST_PYLIB")})
        raise OSError("stop before launch")

    monkeypatch.setattr(agent_runner, "run", functools.partial(agent_runner.run, popen=popen))
    result = claude_run(review, command)
    return result, seen


def extra_repo(tmp_path) -> Path:
    """A granted directory that is a git repository, with one file in it."""
    path = tmp_path / "upstream"
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / "README.md").write_text("upstream\n", encoding="utf-8")
    return path


@darwin
def test_both_sides_grant_the_path_and_its_git_directories(tmp_path, monkeypatch):
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    explorer_on_claude(review, "reads: [upstream]\n")
    extra = extra_repo(tmp_path)
    grant(review.home, [extra])
    result, seen = launch(review, monkeypatch, tmp_path)
    assert seen, f"the launch never reached popen: {result}"
    files = seen["config"]["filesystem"]
    for path in [extra, *_git_dirs(extra)]:
        assert str(path) in files["allowRead"], sorted(files["allowRead"])  # 2. readable
        assert str(path) in files["denyWrite"], files["denyWrite"]           # 2. and never writable


@darwin
@pytest.mark.parametrize("profile_extra, project, side, cls", [
    ("reads: [upstream]\n", None, "sandbox", "upstream"),   # 3. profile only: the project side is missing
], ids=["profile only"])
def test_a_profile_class_without_a_project_grant_refuses_to_start(tmp_path, monkeypatch, profile_extra, project, side, cls):
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    explorer_on_claude(review, profile_extra)
    result, seen = launch(review, monkeypatch, tmp_path)
    assert not seen, "the launch reached popen with one side declared"
    assert result["subtype"] == "spawn_failed", result
    assert cls in result["result"] and side in result["result"].lower(), result["result"]


def fleet_with_reader(review):
    """The explorer on Claude with no reads of its own, beside the tester whose profile declares upstream."""
    claude_explorer(review)
    write(review.repo / ".blast" / "profiles" / f"{PROFILE_NAME}.yaml", BASE_PROFILE + "reads: [upstream]\n")
    write(review.repo / ".blast" / "roles" / "tester" / "role.yaml",  # a project override that inherits the prompt
          f"schema: role.blast/v1\nname: tester\nprofile: {PROFILE_NAME}\n")
    fake_claude(review)


@darwin
def test_a_project_grant_leaves_a_role_without_reads_unchanged(tmp_path, monkeypatch):
    """Another role declares the class: this role (no reads) still starts, and its allowRead gains nothing."""
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    fleet_with_reader(review)
    extra = extra_repo(tmp_path)
    grant(review.home, [extra])
    result, seen = launch(review, monkeypatch, tmp_path)
    assert seen, f"a role without reads was refused: {result}"
    files = seen["config"]["filesystem"]
    for path in [extra, *_git_dirs(extra)]:
        assert str(path) not in files["allowRead"] and str(path) not in files["denyWrite"], path


@darwin
def test_a_project_class_no_profile_lists_is_a_config_error(tmp_path, monkeypatch):
    """The project grants upstream but no profile in the fleet declares it: refuse, and name the class."""
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    claude_explorer(review)
    fake_claude(review)
    grant(review.home, [extra_repo(tmp_path)])
    result, seen = launch(review, monkeypatch, tmp_path)
    assert not seen, "the launch reached popen with an unlisted class"
    assert result["subtype"] == "spawn_failed", result
    assert "upstream" in result["result"], result["result"]


@darwin
def test_a_grant_keeps_the_policy_and_pylib_in_the_run_root(tmp_path, monkeypatch):
    """With a grant, the run root must still hold policy.json and pylib: nothing lands in the repo or its git dir."""
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    explorer_on_claude(review, "reads: [upstream]\n")
    extra = extra_repo(tmp_path)
    grant(review.home, [extra])
    result, seen = launch(review, monkeypatch, tmp_path)
    assert seen, f"the launch never reached popen: {result}"
    config = Path(seen["command"][3]).resolve()
    for place in (review.repo, extra):
        assert not config.is_relative_to(place.resolve()), f"policy.json is written inside {place}"
        assert not list(place.rglob("policy.json")), f"policy.json left in {place}"
    pylib = [seen["env"][k] for k in ("PYTHONPATH", "BLAST_PYLIB") if k in seen["env"]]
    assert pylib, sorted(seen["env"])
    assert seen["pylib_dirs"] and all(seen["pylib_dirs"].values()), f"pylib missing at launch: {seen['pylib_dirs']}"
    for entry in pylib:
        assert Path(entry).resolve().parent == config.parent, f"{entry} is not in the run root of {config}"


@darwin
@pytest.mark.parametrize("case", [
    "blast home", "blast home inside the grant", "user home", "keychain", "login file", "missing path",
])
def test_a_granted_path_that_overlaps_protected_state_or_is_missing_is_refused(tmp_path, monkeypatch, case):
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    explorer_on_claude(review, "reads: [upstream]\n")
    paths = {
        "blast home": review.home,                                          # the board itself
        "blast home inside the grant": review.home.parent,                  # a grant that contains the board
        "user home": Path.home(),                                           # the whole user home
        "keychain": Path.home() / "Library" / "Keychains",                  # the macOS Keychain
        "login file": review.home / ClaudeRuntime.TOKEN_FILE,               # the run's login file
        "missing path": tmp_path / "does-not-exist",
    }
    grant(review.home, [paths[case]])
    result, seen = launch(review, monkeypatch, tmp_path)
    assert not seen, f"{case}: the launch reached popen"
    assert result["subtype"] == "spawn_failed" and result["ok"] is False, result


@darwin
def test_the_prompt_names_the_extra_read_only_path(tmp_path, monkeypatch):
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    explorer_on_claude(review, "reads: [upstream]\n")
    extra = extra_repo(tmp_path)
    grant(review.home, [extra])
    result, seen = launch(review, monkeypatch, tmp_path)
    assert seen, f"the launch never reached popen: {result}"
    text = " ".join(seen["command"])
    assert str(extra) in text and "read-only" in text.lower(), text[:400]  # 5. the prompt says so


# -- feature: blast set writes and clears sandbox.reads ------------------------------------------

@pytest.fixture
def project(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)  # the project resolves from the working directory
    init_project(home, TEST_PROJECT, roots=[str(repo)])
    monkeypatch.delenv("BLAST_ITEM", raising=False)
    import blast.core
    monkeypatch.setattr(blast.core, "default_embedder", FakeEmbedder)  # engines the CLI builds

    def run(*argv, item=None):
        if item:
            monkeypatch.setenv("BLAST_ITEM", item)
        else:
            monkeypatch.delenv("BLAST_ITEM", raising=False)
        code = main(["--home", str(home), "set", *argv])
        out = capsys.readouterr()
        return code, out.out, out.err

    run.home = home
    run.path = lambda: load_project(home, TEST_PROJECT).dir / PROJECT_FILE
    return run


def test_set_writes_and_clears_the_sandbox_reads_round_trip(project, tmp_path):
    extra = extra_repo(tmp_path)
    code, _, err = project("--sandbox-read", f"upstream={extra}")  # feature 6: write
    assert code == 0, err
    stored = json.loads(project.path().read_text(encoding="utf-8")).get("sandbox", {})
    assert [Path(p).resolve() for p in stored["reads"]["upstream"]] == [extra.resolve()], stored
    code, _, err = project("--unset-sandbox-read", "upstream")  # feature 6: clear
    assert code == 0, err
    stored = json.loads(project.path().read_text(encoding="utf-8")).get("sandbox", {})
    assert not stored.get("reads", {}).get("upstream"), stored


def test_set_refuses_a_sandbox_write_in_an_item_run(project, tmp_path):
    before = project.path().read_bytes()
    code, _, err = project("--sandbox-read", f"upstream={extra_repo(tmp_path)}", item="impl")  # feature 6
    assert code == 2 and "$BLAST_ITEM" in err, err
    assert project.path().read_bytes() == before


# -- integration: real SRT reads the grant and cannot write it ----------------------------------------

@darwin
@needs_srt
def test_real_srt_reads_the_grant_and_cannot_write_it(tmp_path, monkeypatch):
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    monkeypatch.setenv("BLAST_SRT", os.environ["BLAST_TEST_SRT"])
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    explorer_on_claude(review, "reads: [upstream]\n")
    extra = extra_repo(tmp_path)
    grant(review.home, [extra])
    script = f"""
import errno, pathlib
assert pathlib.Path({str(extra / 'README.md')!r}).read_text() == 'upstream\\n'
try:
    pathlib.Path({str(extra / 'new.txt')!r}).write_text('x')
except OSError as exc:
    assert exc.errno == errno.EPERM, exc
else:
    raise AssertionError('the granted path is writable')
print(__import__('json').dumps(dict(type='result', subtype='success', is_error=False, result='ok', session_id='s')))
"""
    stand_in = review.bin / "claude"  # a launch only wraps a command named claude
    stand_in.write_text(f"#!{sys.executable}\n{script}\n")
    stand_in.chmod(0o700)
    result = claude_run(review, lambda ctx: [str(stand_in)])
    assert result["ok"], {k: result[k] for k in ("subtype", "result", "stderr") if k in result}
    assert not (extra / "new.txt").exists()
