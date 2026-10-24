from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from blast.cli.wrap import _banner, forward_by_default, _wrap_log_path, _wrap_session_dir, format_banner, inject_claude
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
    home = Path.home() / ".blast"
    banner = format_banner(ex, home, asked=True, injected=True, log_enabled=True, color=False)
    lines = banner.splitlines()

    assert len(lines) == 6  # top border + 4 content lines + bottom border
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
    assert "session  s_test123" in banner
    assert "location ~/.blast / blast" in banner
    assert "log      enabled" in banner
    assert "/tmp/bus" not in banner
    assert "agent" not in banner
    assert "board    on  (skill + prompt + hooks + permissions)" in banner


def test_format_banner_ascii_fallback():
    ex = _fake_extractor()
    stream = _FakeStream(encoding="ascii")
    banner = format_banner(ex, Path("/tmp/blast-home"), asked=True, injected=True, log_enabled=False,
                           stream=stream, color=False)
    lines = banner.splitlines()

    assert len(lines) == 6
    assert lines[0].startswith("+- blast wrap") and lines[0].endswith("+")
    assert lines[-1].startswith("+") and lines[-1].endswith("+")
    assert "◈" not in banner
    assert "*" in banner
    assert "o" in banner
    assert "location /tmp/blast-home / blast" in banner
    assert "log      disabled" in banner


def test_format_banner_color():
    ex = _fake_extractor()
    home = Path("/tmp/blast-home")
    colored = format_banner(ex, home, asked=True, injected=True, log_enabled=True, color=True)
    uncolored = format_banner(ex, home, asked=True, injected=True, log_enabled=True, color=False)

    assert "\033[" in colored
    assert "\033[" not in uncolored


def test_format_banner_board_variations():
    ex = _fake_extractor(project="blast")

    # Not claude (with project set)
    b1 = format_banner(ex, Path("/tmp/blast-home"), asked=True, injected=False,
                       log_enabled=False, color=False)
    assert "board    off (not claude)" in b1

    # No project
    ex.project = None
    b2 = format_banner(ex, Path("/tmp/blast-home"), asked=True, injected=False,
                       log_enabled=False, color=False)
    assert "board    off (no project resolved)" in b2

    # Not asked (--no-blackboard)
    ex.project = "blast"
    b3 = format_banner(ex, Path("/tmp/blast-home"), asked=False, injected=False,
                       log_enabled=False, color=False)
    assert "board    off (--no-blackboard)" in b3


def test_banner_prints_to_stderr(monkeypatch):
    ex = _fake_extractor()
    err = _FakeStream(encoding="utf-8")
    monkeypatch.setattr("sys.stderr", err)

    _banner(ex, Path("/tmp/blast-home"), asked=True, injected=True, log_enabled=False)
    output = err.getvalue()

    assert "blast wrap" in output
    assert "location /tmp/blast-home / blast" in output
    assert "╭" in output
    assert output.endswith("\n\n")  # empty line below banner


def test_format_banner_shows_blast_home_without_log_path():
    ex = _fake_extractor(bus_path="/secret/path/capture.jsonl")
    banner = format_banner(ex, Path.home() / ".blast", asked=True, injected=True,
                           log_enabled=True, color=False)
    assert "~/.blast" in banner
    assert "enabled" in banner
    assert "capture.jsonl" not in banner
    assert "/secret/path" not in banner


def test_wrap_log_path_is_disabled_by_default(tmp_path):
    args = SimpleNamespace(home=str(tmp_path), log_file=None, log=False)

    assert _wrap_log_path(args, "session_42") is None


def test_wrap_log_flag_uses_session_folder_and_sanitizes_session_id(tmp_path):
    args = SimpleNamespace(home=str(tmp_path), log_file=None, log=True)
    path = _wrap_log_path(args, "../../session:42")

    assert path == tmp_path / "sessions" / "session_42" / "capture.jsonl"
    assert _wrap_session_dir(args, "../../session:42") == path.parent


def test_wrap_log_path_honors_explicit_log(tmp_path):
    custom = tmp_path / "captures" / "manual.jsonl"
    args = SimpleNamespace(home=str(tmp_path), log_file=str(custom), log=False)

    assert _wrap_log_path(args, "session_42") == custom


def test_log_file_enables_capture_without_log_flag(tmp_path):
    from blast.cli import build_parser

    args = build_parser().parse_args(["wrap", "--log-file", "custom.jsonl", "--", "claude"])
    assert _wrap_log_path(args, "session_42") == Path("custom.jsonl")


def test_log_flag_uses_default_path_from_cli(tmp_path):
    from blast.cli import build_parser

    args = build_parser().parse_args(["--home", str(tmp_path), "wrap", "--log", "--", "claude"])
    assert _wrap_log_path(args, "session_42") == tmp_path / "sessions" / "session_42" / "capture.jsonl"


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
    assert '<open_topics project="test"' in prompt
    listing = prompt.index("t_startup  0/3 turns")
    assert "Startup context" in prompt
    assert prompt.index("AskUserQuestion") > listing


def test_wrapped_system_prompt_caps_listed_topics(tmp_path):
    from blast.cli.wrap import MAX_PICKER_TOPICS, _wrapped_system_prompt

    engine = bound_engine(tmp_path, embedder=FakeEmbedder())
    for i in range(MAX_PICKER_TOPICS + 2):
        engine.declare_topic(f"t_cap{i}", f"Topic {i}", target="t", budget_max_turns=3)
    ex = _fake_extractor(project="test")
    ex.cwd = str(tmp_path)
    args = SimpleNamespace(home=str(tmp_path), project=None, project_sub=None)

    prompt = _wrapped_system_prompt(args, ex)

    assert prompt.count("0/3 turns") == MAX_PICKER_TOPICS
    assert "... 2 more open topic(s); `blast bb ls` lists all" in prompt


def test_wrapped_system_prompt_skips_topic_picker_without_open_topics(tmp_path):
    from blast.cli.wrap import _wrapped_system_prompt

    bound_engine(tmp_path, embedder=FakeEmbedder())
    ex = _fake_extractor(project="test")
    ex.cwd = str(tmp_path)
    args = SimpleNamespace(home=str(tmp_path), project=None, project_sub=None)

    prompt = _wrapped_system_prompt(args, ex)

    assert prompt.startswith("This is a Blast session.")
    assert "AskUserQuestion" not in prompt
    assert "topic_picker" not in prompt


def test_wrapped_system_prompt_appends_global_then_project_instructions(tmp_path):
    from blast.cli.wrap import INSTRUCTIONS_FILE, _wrapped_system_prompt

    engine = bound_engine(tmp_path, embedder=FakeEmbedder())
    (tmp_path / INSTRUCTIONS_FILE).write_text("Implement in a worktree.\n", encoding="utf-8")
    (Path(engine.project_dir) / INSTRUCTIONS_FILE).write_text("Run pytest first.", encoding="utf-8")
    ex = _fake_extractor(project="test")
    ex.cwd = str(tmp_path)
    args = SimpleNamespace(home=str(tmp_path), project=None, project_sub=None)

    prompt = _wrapped_system_prompt(args, ex)

    assert prompt.startswith("This is a Blast session.")
    assert '<instructions scope="global"' in prompt
    assert prompt.index("Implement in a worktree.") < prompt.index("Run pytest first.")


def test_wrapped_system_prompt_skips_missing_or_empty_instructions(tmp_path):
    from blast.cli.wrap import INSTRUCTIONS_FILE, _wrapped_system_prompt

    bound_engine(tmp_path, embedder=FakeEmbedder())
    (tmp_path / INSTRUCTIONS_FILE).write_text("  \n", encoding="utf-8")
    ex = _fake_extractor(project="test")
    ex.cwd = str(tmp_path)
    args = SimpleNamespace(home=str(tmp_path), project=None, project_sub=None)

    assert "<instructions" not in _wrapped_system_prompt(args, ex)



def test_forward_capture_is_the_default_only_for_claude_on_the_real_api(monkeypatch):
    monkeypatch.setattr("blast.cli.wrap.shutil.which", lambda name: "/usr/bin/openssl")
    plain = SimpleNamespace(upstream=None)
    assert forward_by_default(["claude"], plain, {})
    assert forward_by_default(["/opt/bin/claude", "-p", "x"], plain, {})
    assert not forward_by_default(["codex"], plain, {})
    assert not forward_by_default(["claude"], SimpleNamespace(upstream="https://gw.example"), {})
    assert not forward_by_default(["claude"], plain, {"ANTHROPIC_BASE_URL": "https://gw.example"})
    monkeypatch.setattr("blast.cli.wrap.shutil.which", lambda name: None)
    assert not forward_by_default(["claude"], plain, {})


def test_format_banner_shows_capture_mode():
    banner = format_banner(_fake_extractor(), Path("/tmp/home"), True, True, False, color=False,
                           capture="https proxy")
    assert "capture  https proxy" in banner
