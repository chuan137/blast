from blast.cli import main


def test_completion_reads_command_context(capsys):
    def complete(*words):
        assert main(["autocompletion", "--complete", *words]) == 0
        return capsys.readouterr().out.splitlines()

    assert "report" in complete("--project", "bb", "bb")
    assert "--blocked" in complete("bb", "report")
    assert "report" not in complete("project")
    assert complete("bb", "declare", "--approve") == ["none", "writes", "all"]
    assert "blame" in complete("code")
    assert "--porcelain" in complete("code", "blame")


def test_completion_install_preserves_existing_zshrc(tmp_path, monkeypatch):
    monkeypatch.setenv("ZDOTDIR", str(tmp_path))
    rc = tmp_path / ".zshrc"
    rc.write_text("export COLOR=blue")
    for _ in range(2):
        assert main(["autocompletion", "zsh", "--install"]) == 0
    assert rc.read_text().splitlines() == ["export COLOR=blue", 'eval "$(blast autocompletion zsh)"']
