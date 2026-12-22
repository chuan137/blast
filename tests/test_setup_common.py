import json
import shlex
import pytest

from blast.cli.setup_common import blast_executable, load_settings, project_root, save_settings


@pytest.mark.parametrize("worktree", [False, True])
def test_project_root_handles_git_directories_and_worktrees(tmp_path, worktree):
    marker = tmp_path / ".git"
    if worktree:
        marker.write_text("gitdir: /other/worktree")
    else:
        marker.mkdir()
    sub = tmp_path / "pkg"
    sub.mkdir()
    assert project_root(sub) == tmp_path
    outside = tmp_path.parent / "outside"
    assert project_root(outside) == outside.resolve()


@pytest.mark.parametrize("source", ["argv", "path", "python"])
def test_blast_executable_quotes_paths(tmp_path, monkeypatch, source):
    import blast.cli.setup_common as common

    executable = tmp_path / "directory with spaces" / "blast"
    executable.parent.mkdir()
    executable.touch()
    monkeypatch.setattr(common.sys, "argv", [str(executable) if source == "argv" else "pytest"])
    monkeypatch.setattr(common.shutil, "which", lambda name: str(executable) if source == "path" else None)
    python = str(tmp_path / "python with spaces")
    monkeypatch.setattr(common.sys, "executable", python)
    expected = [python, "-m", "blast.cli"] if source == "python" else [str(executable.resolve())]
    assert shlex.split(blast_executable()) == expected


def test_settings_round_trip_and_invalid_json(tmp_path):
    path = tmp_path / "nested" / "settings.json"
    assert load_settings(path) == {}
    settings = {"env": {"BLAST_HOME": "/home with spaces"}, "hooks": {}}
    save_settings(path, settings)
    assert load_settings(path) == settings
    assert json.loads(path.read_text()) == settings
    assert not path.with_suffix(".json.tmp").exists()
    path.write_text("{invalid")
    with pytest.raises(SystemExit, match="is not valid JSON"):
        load_settings(path)


def test_setup_claude_skill_installs_skill_and_permissions(tmp_path):
    import json
    from blast.cli.setup_claude import setup_claude, status_claude, uninstall_claude
    from blast.cli.setup_common import SKILL_SRC
    lines = setup_claude(str(tmp_path), skill=True)
    skills_dir = tmp_path / ".claude" / "skills"
    skill = skills_dir / "blast" / "SKILL.md"
    assert skill.read_text() == SKILL_SRC.read_text()
    # The lead skill is installed from its tracked source alongside /blast.
    lead = skills_dir / "lead" / "SKILL.md"
    lead_src = SKILL_SRC.parent.parent / "lead" / "SKILL.md"
    assert lead.read_text() == lead_src.read_text()
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    assert "Bash(blast bb:*)" in settings["permissions"]["allow"]
    assert "Bash(uv run pytest:*)" in settings["permissions"]["allow"]  # lead's perms
    assert "hooks" not in settings
    assert any(line.startswith("skill") for line in lines)
    assert any("/lead" in line for line in lines)

    st_on = "\n".join(status_claude(str(tmp_path), project="demo"))
    assert "/blast   enabled" in st_on and "perms    enabled" in st_on

    uninstall_claude(str(tmp_path))
    assert not skill.exists()
    assert not lead.exists()
    st_off = "\n".join(status_claude(str(tmp_path), project="demo"))
    assert "/blast   disabled" in st_off and "perms    disabled" in st_off


def test_installed_perms_cover_every_blast_group_the_skills_declare():
    """`blast setup claude`'s allowlist must grant every `blast <group>` the installed
    skills advertise in their `allowed-tools`, or an agent hits a prompt for a command
    its own skill offers. Parses the skills as the source of truth (no drift)."""
    import re
    from blast.cli.setup_claude import ALLOW, SKILLS
    from blast.cli.setup_common import SKILL_SRC

    installed = set(ALLOW)
    declared: set[str] = set()
    for name in SKILLS:
        text = (SKILL_SRC.parent.parent / name / "SKILL.md").read_text(encoding="utf-8")
        m = re.search(r"^allowed-tools:\s*(.+)$", text, re.MULTILINE)
        if not m:
            continue
        for tool in (t.strip() for t in m.group(1).split(",")):
            # Normalise `uv run blast <g>` and `blast <g>` to the bare-group grant.
            g = re.fullmatch(r"Bash\((?:uv run )?blast ([\w ]+):\*\)", tool)
            if g:
                declared.add(f"Bash(blast {g.group(1)}:*)")
    assert declared, "no blast grants parsed from skills — frontmatter format changed?"
    missing = {d for d in declared if d not in installed}
    assert not missing, f"skills declare these blast grants but setup does not install them: {sorted(missing)}"
    # Every granted blast group must also ship its `uv run blast …` in-repo twin.
    for rule in installed:
        if rule.startswith("Bash(blast "):
            twin = rule.replace("Bash(blast ", "Bash(uv run blast ")
            assert twin in installed, f"{rule} is missing its `uv run` twin {twin}"
