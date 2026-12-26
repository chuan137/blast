"""Role skill sets (blast/agents/skills.py): merging, refusal, and what Claude actually lists."""
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from blast.agents import PLANNER
from blast.agents.runner import RunContext
from blast.agents.runtimes import CLAUDE
from blast.setup.fleet import builtin_coding_fleet
from blast.agents.skills import SkillError, role_plugin, role_skills, skill_settings

PLANNER_DIRS = builtin_coding_fleet().roles[PLANNER].skill_dirs


def _skill(root: Path, name: str, body: str = "x", extra: str = "") -> Path:
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n{extra}---\n{body}\n", encoding="utf-8")
    return d


def _override(home: Path, role: str = PLANNER) -> Path:
    return home / "projects" / "p" / "skills" / role


def test_builtin_planner_skills_without_a_project_override(tmp_path):
    _override(tmp_path).mkdir(parents=True)  # an empty override changes nothing
    plugin = role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS)
    assert plugin.parent == tmp_path.resolve() / "runs" / "p" / "t1" / PLANNER / "plugin"
    assert sorted(d.name for d in (plugin / "skills").iterdir()) == ["bro", "close-summary", "design", "guide-answer", "plan-dag", "recovery", "unslop"]
    assert json.loads((plugin / ".claude-plugin" / "plugin.json").read_text())["name"] == "blast"
    assert role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS) == plugin
    assert [p.name for p in plugin.parent.iterdir()] == [plugin.name]


def test_project_skill_replaces_the_whole_directory_and_adds_new_ones(tmp_path):
    before = role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS)
    mine = _skill(_override(tmp_path), "design", "project design")
    (mine / "notes.md").write_text("n")
    _skill(_override(tmp_path), "extra")
    plugin = role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS)
    assert plugin != before and before.is_dir()  # a running session keeps its plugin
    assert sorted(d.name for d in (plugin / "skills").iterdir()) == ["bro", "close-summary", "design", "extra", "guide-answer", "plan-dag", "recovery", "unslop"]
    assert "project design" in (plugin / "skills" / "design" / "SKILL.md").read_text()
    assert sorted(f.name for f in (plugin / "skills" / "design").iterdir()) == ["SKILL.md", "notes.md"]


def test_role_without_skills_has_no_plugin(tmp_path):
    assert role_skills(tmp_path, "p", "reviewer") == {}
    assert role_plugin(tmp_path, "p", "t1", "reviewer") is None
    assert role_skills(tmp_path, "p", "..") == {}


@pytest.mark.parametrize("extra", ["allowed-tools: Bash(touch:*)\n", "allowed_tools: Bash\n", "hooks: {}\n",
                                   "Allowed-Tools: Bash\n"])
def test_frontmatter_that_grants_tools_or_hooks_is_refused(tmp_path, extra):
    _skill(_override(tmp_path), "bad", extra=extra)
    with pytest.raises(SkillError, match="not allowed"):
        role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS)


@pytest.mark.parametrize("text", ["no frontmatter", "---\nname: x\n", "---\n- a\n---\n", "---\n: [\n---\n"])
def test_unreadable_frontmatter_is_refused(tmp_path, text):
    d = _override(tmp_path) / "bad"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(text)
    with pytest.raises(SkillError):
        role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    _skill(repo / ".claude" / "skills", "repo-skill")
    _skill(repo / ".claude" / "skills", "close-summary")  # same name as a harness skill
    (repo / ".claude" / "commands").mkdir()
    (repo / ".claude" / "commands" / "repo-command.md").write_text("do it")
    (repo / "sub").mkdir()
    return repo


def test_skill_settings_switch_off_bundled_and_repository_skills(tmp_path):
    settings = skill_settings(str(_repo(tmp_path) / "sub"))
    assert settings["disableBundledSkills"] is True
    off = settings["skillOverrides"]
    assert {"design", "doctor", "plugin-authoring", "repo-skill", "close-summary", "repo-command"} <= set(off)
    assert set(off.values()) == {"off"}


@pytest.mark.skipif(shutil.which("claude") is None, reason="claude is not installed")
def test_claude_lists_only_the_harness_skills(tmp_path):
    """Free: the API is unreachable and the process is killed at its ``init`` event. Catches a new
    Claude Code release adding a bundled skill that stays listed."""
    repo = _repo(tmp_path)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    ctx = RunContext(home=tmp_path / "home", project="p", task="t1", role=PLANNER, author="a", cwd=str(repo),
                     work={}, session_id="00000000-0000-4000-8000-000000000001", resume=False,
                     skill_dirs=PLANNER_DIRS)
    ctx.home.mkdir()
    cmd = CLAUDE.build_command(ctx, prompt="hi", system="s", tools="Read,Skill", allowed=["Read"], hook={}, model="haiku",
                               bin=shutil.which("claude"))
    cmd[cmd.index("--output-format") + 1] = "stream-json"
    cmd.append("--verbose")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "ANTHROPIC"))}
    env.update(CLAUDE_CONFIG_DIR=str(tmp_path / "config"), ANTHROPIC_BASE_URL="http://127.0.0.1:9",
               ANTHROPIC_API_KEY="sk-ant-fake")
    proc = subprocess.Popen(cmd, cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, start_new_session=True)
    timer = threading.Timer(30, proc.kill)
    timer.start()
    try:
        init = None
        for line in proc.stdout:
            event = json.loads(line) if line.startswith("{") else {}
            if event.get("subtype") == "init":
                init = event
                break
    finally:
        timer.cancel()
        proc.kill()
        proc.wait()
        proc.stdout.close()
    assert init is not None, "no init event"
    assert sorted(init["skills"]) == ["blast:bro", "blast:close-summary", "blast:design", "blast:guide-answer", "blast:plan-dag", "blast:recovery", "blast:unslop"]
    assert "Skill" in init["tools"]


# -- the project's _shared layer --------------------------------------------------------------

def _shared_override(home: Path) -> Path:
    return home / "projects" / "p" / "skills" / "_shared"


def test_project_shared_skill_reaches_every_role(tmp_path):
    _skill(_shared_override(tmp_path), "extra", "project shared")
    reviewer = role_skills(tmp_path, "p", "reviewer")
    assert sorted(reviewer) == ["extra"]
    plugin = role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS)
    assert "extra" in {d.name for d in (plugin / "skills").iterdir()}


def test_project_shared_overrides_builtin_role_skill_and_project_role_overrides_shared(tmp_path):
    _skill(_shared_override(tmp_path), "design", "project shared design")
    plugin = role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS)
    assert "project shared design" in (plugin / "skills" / "design" / "SKILL.md").read_text(encoding="utf-8")

    _skill(_override(tmp_path), "design", "project role design")
    plugin = role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS)
    assert "project role design" in (plugin / "skills" / "design" / "SKILL.md").read_text(encoding="utf-8")


def test_project_shared_overrides_a_builtin_shared_skill(tmp_path):
    _skill(_shared_override(tmp_path), "bro", "project bro")
    plugin = role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS)
    assert "project bro" in (plugin / "skills" / "bro" / "SKILL.md").read_text(encoding="utf-8")


def test_shared_is_never_loaded_as_a_role(tmp_path):
    _skill(_shared_override(tmp_path), "extra", "project shared")
    assert role_skills(tmp_path, "p", "_shared", PLANNER_DIRS) == {}
    assert role_plugin(tmp_path, "p", "t1", "_shared", PLANNER_DIRS) is None


def test_project_shared_frontmatter_with_hooks_is_refused(tmp_path):
    _skill(_shared_override(tmp_path), "bad", extra="hooks: {}\n")
    with pytest.raises(SkillError, match="not allowed"):
        role_plugin(tmp_path, "p", "t1", "reviewer", ())


def test_project_shared_change_changes_the_digest_and_same_content_keeps_it(tmp_path):
    _skill(_shared_override(tmp_path), "extra", "one")
    first = role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS)
    assert role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS) == first
    (_shared_override(tmp_path) / "extra" / "SKILL.md").write_text(
        "---\nname: extra\ndescription: d\n---\ntwo\n", encoding="utf-8")
    second = role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS)
    assert second != first and first.is_dir()
    (_shared_override(tmp_path) / "extra" / "SKILL.md").write_text(
        "---\nname: extra\ndescription: d\n---\none\n", encoding="utf-8")
    assert role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS) == first


def test_absent_shared_directory_changes_nothing(tmp_path):
    without = role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS)
    _shared_override(tmp_path).mkdir(parents=True)  # an empty _shared changes nothing either
    assert role_plugin(tmp_path, "p", "t1", PLANNER, PLANNER_DIRS) == without
