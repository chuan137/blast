from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from blast.cli.wrap import (_banner, _wrap_log_path, _wrap_session_dir, project_at_home, format_banner,
                            forward_by_default)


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
    banner = format_banner(ex, home, log_enabled=True, color=False, capture="https proxy")
    lines = banner.splitlines()

    assert len(lines) == 6  # top border + 4 rows + bottom border
    assert lines[0].startswith("╭─ blast wrap") and lines[0].endswith("╮")
    assert lines[-1].startswith("╰") and lines[-1].endswith("╯")
    assert banner.endswith("\n")

    # Check that each interior line has the box character and consistent length
    for line in lines[1:-1]:
        assert line.startswith("│ ")
        assert line.endswith(" │")
        assert len(line) == len(lines[0])

    assert lines[1].startswith("│ project  blast ")  # default home is left out
    assert "@" not in banner
    assert "session  s_test123" in banner
    assert "capture  https proxy" in banner
    assert "log      enabled" in banner
    assert "/tmp/bus" not in banner
    assert "board" not in banner


def test_format_banner_ascii_fallback():
    ex = _fake_extractor()
    stream = _FakeStream(encoding="ascii")
    banner = format_banner(ex, Path("/tmp/blast-home"), log_enabled=False,
                           stream=stream, color=False)
    lines = banner.splitlines()

    assert len(lines) == 6
    assert lines[0].startswith("+- blast wrap") and lines[0].endswith("+")
    assert lines[-1].startswith("+") and lines[-1].endswith("+")
    assert "╭" not in banner
    assert "project  blast@/tmp/blast-home" in banner
    assert "log      disabled" in banner


def test_format_banner_color():
    ex = _fake_extractor()
    home = Path("/tmp/blast-home")
    colored = format_banner(ex, home, log_enabled=True, color=True)
    uncolored = format_banner(ex, home, log_enabled=True, color=False)

    assert "\033[" in colored
    assert "\033[" not in uncolored


def test_banner_prints_to_stderr(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    ex = _fake_extractor()
    err = _FakeStream(encoding="utf-8", isatty=True)
    monkeypatch.setattr("sys.stderr", err)

    _banner(ex, Path("/tmp/blast-home"), log_enabled=False)
    output = err.getvalue()

    assert "blast wrap" in output
    assert "project  blast@/tmp/blast-home" in output
    assert "╭" in output
    assert output.endswith("\n\n")  # empty line below banner


def test_banner_suppressed_on_non_tty_stderr(monkeypatch):
    err = _FakeStream(encoding="utf-8", isatty=False)
    monkeypatch.setattr("sys.stderr", err)
    _banner(_fake_extractor(), Path("/tmp/blast-home"), log_enabled=False)
    assert err.getvalue() == ""


def _reason(result, outcome="error", subtype=None):
    from blast.harness import admit
    data = {"result": result}
    if subtype:
        data["subtype"] = subtype
    runs = [{"finish_idx": 1, "finished": {"outcome": outcome, "data": data}}]
    orig = admit.pair_runs
    admit.pair_runs = lambda e, item=None: runs
    try:
        return admit.failed_item_reason([], "k")
    finally:
        admit.pair_runs = orig


def test_reason_ignores_banner_borders_and_names_outcome():
    banner = "╭─ blast wrap ───╮\n│ project  x │\n╰────────────────╯\n"
    r = _reason(banner, outcome="abandoned", subtype="exit_-9")
    assert r.splitlines()[0] == "Retries exhausted (abandoned, exit_-9)"
    assert "╭" not in r and "╰" not in r


def test_reason_first_line_has_no_dangling_last_run_output():
    r = _reason("some output\nAPI Error: 502 bad")
    first = r.splitlines()[0]
    assert first == "API Error: 502 bad"  # the error is the title; the attempt count is the first point
    assert r.splitlines()[1] == "Retries exhausted after 1 attempt"
    assert not first.endswith("last run output:")


def test_format_banner_shows_blast_home_without_log_path():
    ex = _fake_extractor(bus_path="/secret/path/capture.jsonl")
    banner = format_banner(ex, Path.home() / ".blast",
                           log_enabled=True, color=False)
    assert "project  blast " in banner
    assert "enabled" in banner
    assert "capture.jsonl" not in banner
    assert "/secret/path" not in banner


def test_project_at_home_omits_default_home(tmp_path):
    assert project_at_home("blast", Path.home() / ".blast") == "blast"
    assert project_at_home("blast", Path("~/.blast")) == "blast"
    assert project_at_home("blast", Path.home() / "work" / "bh") == "blast@~/work/bh"
    assert project_at_home(None, tmp_path) == f"none@{tmp_path}"


def test_wrap_log_path_is_disabled_by_default(tmp_path):
    args = SimpleNamespace(home=str(tmp_path), log_file=None, log=False)

    assert _wrap_log_path(args, "session_42") is None


def test_wrap_log_flag_uses_bus_session_folder_and_sanitizes_session_id(tmp_path):
    args = SimpleNamespace(home=str(tmp_path), log_file=None, log=True)
    path = _wrap_log_path(args, "../../session:42")

    assert path == tmp_path / "bus" / "sessions" / "session_42" / "capture.jsonl"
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
    assert _wrap_log_path(args, "session_42") == tmp_path / "bus" / "sessions" / "session_42" / "capture.jsonl"


def test_merge_settings_removes_old_blast_hooks_but_keeps_other_hooks():
    from blast.cli.setup_claude import merge_settings

    old = {"hooks": {
        "SessionStart": [
            {"hooks": [{"type": "command", "command": "/usr/bin/blast hook session-start"}]},
            {"hooks": [{"type": "command", "command": "other startup hook"}]},
        ],
        "Stop": [
            {"hooks": [{"type": "command", "command": "/Users/x/.venv/bin/blast hook stop"}]},
        ],
    }}
    settings = merge_settings(old)
    assert settings["hooks"] == {
        "SessionStart": [{"hooks": [{"type": "command", "command": "other startup hook"}]}]
    }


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


def test_failed_item_reason_carries_the_error_line_past_the_banner():
    from blast.harness.admit import RUN_RESULT_MAX_CHARS, failed_item_reason
    from blast.core.items import AGENT_FINISHED  # noqa: F401
    banner = "╭─ blast wrap\n" + "│ line\n" * (RUN_RESULT_MAX_CHARS // 5)
    err = "API Error: 502 blast learn proxy: upstream: <urlopen error [SSL: CERTIFICATE_VERIFY_FAILED]>"
    from blast.harness import admit
    entries = [{"kind": "x"}]
    orig = admit.pair_runs
    admit.pair_runs = lambda e, item=None: [{"finish_idx": 1, "finished": {"outcome": "error",
                                             "data": {"result": banner + err}}}]
    try:
        reason = failed_item_reason(entries, "k")
    finally:
        admit.pair_runs = orig
    assert "API Error: 502" in reason.splitlines()[0]
