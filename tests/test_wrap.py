from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from blast.cli.wrap import _banner, format_banner, inject_claude
from fakes import FakeEmbedder, bound_engine


def _fake_extractor(session_id="s_test123", project="blast", channel="extract", bus_path="/tmp/bus"):
    ex = MagicMock()
    ex.session_id = session_id
    ex.project = project
    ex.channel = channel
    ex.bus = MagicMock()
    ex.bus.path = MagicMock(return_value=Path(bus_path))
    return ex


class _FakeStream:
    def __init__(self, encoding="utf-8", isatty=False):
        self.encoding = encoding
        self._isatty = isatty
        self.buffer = []

    def isatty(self):
        return self._isatty

    def write(self, s):
        self.buffer.append(s)

    def getvalue(self):
        return "".join(self.buffer)


def test_format_banner_unicode():
    ex = _fake_extractor()
    cmd = ["claude"]
    banner = format_banner(ex, cmd, asked=True, injected=True, color=False)
    lines = banner.splitlines()

    assert len(lines) == 7  # top border + 5 content lines + bottom border
    assert lines[0].startswith("╭─ blast wrap") and lines[0].endswith("╮")
    assert lines[-1].startswith("╰") and lines[-1].endswith("╯")
    assert banner.endswith("\n")

    # Check that each interior line has the box character and consistent length
    for line in lines[1:-1]:
        assert line.startswith("│ ")
        assert line.endswith(" │")
        assert len(line) == len(lines[0])

    # Check icon and info side-by-side
    assert "◈" in banner
    assert "○" in banner
    assert "agent   claude" in banner
    assert "session s_test123" in banner
    assert "project blast" in banner
    assert "/tmp/bus" in banner
    assert "board   on  (skill + prompt + hooks + permissions)" in banner


def test_format_banner_ascii_fallback():
    ex = _fake_extractor()
    cmd = ["claude"]
    stream = _FakeStream(encoding="ascii")
    banner = format_banner(ex, cmd, asked=True, injected=True, stream=stream, color=False)
    lines = banner.splitlines()

    assert len(lines) == 7
    assert lines[0].startswith("+- blast wrap") and lines[0].endswith("+")
    assert lines[-1].startswith("+") and lines[-1].endswith("+")
    assert "◈" not in banner
    assert "*" in banner
    assert "o" in banner
    assert "agent   claude" in banner


def test_format_banner_color():
    ex = _fake_extractor()
    cmd = ["claude"]
    colored = format_banner(ex, cmd, asked=True, injected=True, color=True)
    uncolored = format_banner(ex, cmd, asked=True, injected=True, color=False)

    assert "\033[" in colored
    assert "\033[" not in uncolored


def test_format_banner_board_variations():
    ex = _fake_extractor(project="blast")

    # Not claude (with project set)
    b1 = format_banner(ex, ["python3", "agent.py"], asked=True, injected=False, color=False)
    assert "board   off (not claude)" in b1

    # No project
    ex.project = None
    b2 = format_banner(ex, ["claude"], asked=True, injected=False, color=False)
    assert "board   off (no project resolved)" in b2

    # Not asked (--no-blackboard)
    ex.project = "blast"
    b3 = format_banner(ex, ["claude"], asked=False, injected=False, color=False)
    assert "board   off (--no-blackboard)" in b3


def test_banner_prints_to_stderr(monkeypatch):
    ex = _fake_extractor()
    err = _FakeStream(encoding="utf-8")
    monkeypatch.setattr("sys.stderr", err)

    _banner(ex, ["claude"], asked=True, injected=True)
    output = err.getvalue()

    assert "blast wrap" in output
    assert "agent   claude" in output
    assert "╭" in output
    assert output.endswith("\n\n")  # empty line below banner


def test_format_banner_bus_home_shortening():
    home_bus = str(Path.home() / ".blast" / "bus" / "extract.jsonl")
    ex = _fake_extractor(bus_path=home_bus)
    banner = format_banner(ex, ["claude"], asked=True, injected=True, color=False)
    assert "~/.blast/bus/extract.jsonl" in banner


def test_inject_claude_adds_skill_hooks_and_permissions(tmp_path, monkeypatch):
    monkeypatch.setattr("blast.cli.wrap.blast_executable", lambda: "blast")
    plugin_dir = tmp_path / "plugin"
    prompt = "blast project blast: 1 open topic"
    cmd = inject_claude(["claude", "--resume"], plugin_dir, prompt)

    assert cmd[:3] == ["claude", "--plugin-dir", str(plugin_dir)]
    assert cmd[5:7] == ["--resume", "--append-system-prompt"]
    assert cmd[7] == prompt
    assert cmd[3] == "--settings"
    settings = json.loads(cmd[4])
    assert {"Stop", "SubagentStop"} <= settings["hooks"].keys()
    assert "SessionStart" not in settings["hooks"]
    assert "Bash(blast bb:*)" in settings["permissions"]["allow"]
    assert (plugin_dir / "skills" / "blast-blackboard" / "SKILL.md").is_file()
    assert (plugin_dir / ".claude-plugin" / "plugin.json").is_file()


def test_inject_claude_removes_old_blast_session_hook_but_keeps_other_hooks():
    from blast.cli.setup_claude import merge_settings

    old = {"hooks": {"SessionStart": [
        {"hooks": [{"type": "command", "command": "/usr/bin/blast hook session-start"}]},
        {"hooks": [{"type": "command", "command": "other startup hook"}]},
    ]}}
    settings = merge_settings(old, "blast")
    assert settings["hooks"]["SessionStart"] == [
        {"hooks": [{"type": "command", "command": "other startup hook"}]}
    ]


def test_inject_claude_appends_to_existing_system_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr("blast.cli.wrap.blast_executable", lambda: "blast")
    cmd = inject_claude(
        ["claude", "--append-system-prompt", "user context"],
        tmp_path / "plugin",
        "Blast context",
    )
    index = cmd.index("--append-system-prompt")
    assert cmd[index + 1] == "user context\n\nBlast context"


def test_wrapped_system_prompt_includes_project_topics(tmp_path):
    from blast.cli.wrap import _wrapped_system_prompt

    engine = bound_engine(tmp_path, embedder=FakeEmbedder())
    engine.declare_topic("t_startup", "Startup context", target="show topic", budget_max_turns=3)
    ex = _fake_extractor(project="test")
    ex.cwd = str(tmp_path)
    args = SimpleNamespace(home=str(tmp_path), project=None, project_sub=None)

    prompt = _wrapped_system_prompt(args, ex)

    assert "This is a Blast session." in prompt
    assert "blast project test" in prompt
    assert 't_startup "Startup context"' in prompt
