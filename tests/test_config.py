import json

import pytest

from blast.setup import config


def test_builtin_role_defaults_match_the_coding_fleet():
    from blast.agents import roles
    from blast.setup.fleet import builtin_coding_fleet

    fleet = builtin_coding_fleet()
    d = config.defaults()
    for name, role in fleet.roles.items():
        assert d[f"roles.{name}.model"] == role.default_model
        assert d[f"roles.{name}.timeout"] == role.timeout
        assert d[f"roles.{name}.effort"] == role.effort
    assert d["roles.planner.resume_within"] == fleet.roles["planner"].resume_within
    assert d["roles.explorer.max_running"] == fleet.roles["explorer"].max_running
    assert d["roles.implementer.max_running"] == fleet.roles["implementer"].max_running
    assert d["comment_budget_usd"] == roles.COMMENT_BUDGET_USD
    from blast.core.items import DEFAULT_MAX_ATTEMPTS, DEFAULT_MAX_COST_USD
    assert d["max_attempts"] == DEFAULT_MAX_ATTEMPTS and d["new_task.max_cost_usd"] == DEFAULT_MAX_COST_USD


def test_no_file_gives_the_defaults(tmp_path):
    assert config.read_config(tmp_path) == {}
    assert config.values(config.read_config(tmp_path)) == config.defaults()


def test_the_file_wins_over_the_default_and_a_flag_over_the_file(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({"roles": {"explorer": {"model": "opus"}}, "max_attempts": 4}))
    cfg = config.read_config(tmp_path)
    r = config.resolve(cfg)
    assert r["roles.explorer.model"] == ("opus", "file") and r["max_attempts"] == (4, "file")
    assert r["roles.reviewer.model"] == ("opus", "default")
    r = config.resolve(cfg, {"roles.explorer.model": "haiku"})
    assert r["roles.explorer.model"] == ("haiku", "flag")


def test_clean_drops_junk(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({
        "roles": {"explorer": {"model": 7, "timeout": 5, "max_running": 3, "bogus": 1}, "nobody": {"model": "x"}},
        "max_attempts": True, "comment_budget_usd": -1, "new_task": {"max_cost_usd": 2}, "other": 1}))
    assert config.read_config(tmp_path) == {"roles": {"explorer": {"max_running": 3}}, "new_task": {"max_cost_usd": 2.0}}
    (tmp_path / "settings.json").write_text("not json")
    assert config.read_config(tmp_path) == {}


def test_check_rejects_unknown_out_of_range_and_wrong_model():
    ok = config.check_config_changes({"roles.explorer.model": "opus", "roles.implementer.timeout": 2400,
                                      "max_attempts": None})
    assert ok == {"roles.explorer.model": "opus", "roles.implementer.timeout": 2400.0, "max_attempts": None}
    for bad in ({"nope": 1}, {"roles.explorer.model": "gpt"}, {"roles.explorer.timeout": 59},
                {"roles.explorer.timeout": 7201}, {"roles.explorer.max_running": 0}, {"roles.explorer.max_running": 1.5},
                {"roles.planner.resume_within": -1}, {"max_attempts": 21}, {"max_attempts": True},
                {"comment_budget_usd": 0}, {"new_task.max_cost_usd": 1e6}, {"roles.planner.max_running": 2}, {}, None):
        with pytest.raises(ValueError):
            config.check_config_changes(bad)
    # one bad entry refuses all
    with pytest.raises(ValueError, match="unknown setting 'x'"):
        config.check_config_changes({"max_attempts": 2, "x": 1})


def test_a_pinned_key_is_refused_naming_its_flag():
    with pytest.raises(config.PinnedError, match="--explorer-model"):
        config.check_config_changes({"roles.explorer.model": "opus"}, {"roles.explorer.model"})


def test_merge_null_resets_and_write_is_atomic(tmp_path):
    cfg = config.merge_config({}, {"max_attempts": 4, "roles.explorer.model": "opus"})
    config.write_config(tmp_path, cfg)
    assert json.loads((tmp_path / "settings.json").read_text()) == {"max_attempts": 4, "roles": {"explorer": {"model": "opus"}}}
    assert [p.name for p in tmp_path.iterdir()] == ["settings.json"]     # no temp file left
    cfg = config.merge_config(config.read_config(tmp_path), {"max_attempts": None})
    config.write_config(tmp_path, cfg)
    assert config.read_config(tmp_path) == {"roles": {"explorer": {"model": "opus"}}}


def test_attempts_default_precedence_end_to_end(tmp_path):
    """task > settings.json > the item's own; an empty settings.json leaves the item's own limit."""
    from blast.core.items import Item
    from blast.harness.admit import ALLOW, DENY, item_retry_gate

    import tests.test_admit as ta
    from fakes import patches_for
    entries = [ta._rec("w", "explorer", max_attempts=5)]
    for n in range(1, 4):
        entries += [ta._start("w", n, "explorer"), ta._finish(n)]
    item = Item.from_record(entries[0])

    def gate(cfg, task_max=None):
        task = {"entries": entries, "patches": patches_for(entries), **({"max_attempts": task_max} if task_max else {})}
        return item_retry_gate(lambda: config.attempts_default(cfg))(item, task, frozenset()).kind

    assert config.attempts_default({}) is None and gate({}) == ALLOW            # empty file: the item's own 5
    assert gate({"max_attempts": 3}) == DENY                                    # the file overrides the item
    assert gate({"max_attempts": 3}, task_max=4) == ALLOW                       # the task overrides both
    assert gate({}, task_max=3) == DENY
    assert config.attempts_default({}, {"max_attempts": 2}) == 2                # a flag counts as set
    assert config.attempts_default(config.merge_config({"max_attempts": 3}, {"max_attempts": None})) is None  # removed: back to the item's


@pytest.mark.parametrize("content", ["{", "[]", '{"roles":{"missing":{}}}', '{"max_attempts":false}',
                                      '{"roles":{"planner":{"effort":"invalid"}}}'])
def test_server_refuses_invalid_global_config_before_starting(tmp_path, content, capsys):
    from blast.server import main

    path = tmp_path / "settings.json"
    path.write_text(content)
    with pytest.raises(SystemExit) as error:
        main(["--home", str(tmp_path), "--no-agents", "--no-embed"])
    assert error.value.code == 2
    assert str(path) in capsys.readouterr().err


def test_default_agent_language_uses_global_file(tmp_path, monkeypatch):
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    monkeypatch.setenv("BLAST_LANG", "de")
    assert config.default_language(tmp_path) == "en"
    path = tmp_path / "settings.json"
    path.write_text('{"lang":"zh"}')
    assert config.checked_config(tmp_path) == {"lang": "zh"}
    assert config.default_language(tmp_path) == "zh"
    path.write_text('{"lang":false}')
    with pytest.raises(ValueError, match="language"):
        config.checked_config(tmp_path)


# -- the memory index switch (feature) ------------------------------------------------------------

def test_ltm_index_inject_is_a_boolean_that_defaults_off_and_the_file_turns_it_on(tmp_path):
    assert "ltm.index_inject" in config.KEYS, "the setting ltm.index_inject does not exist yet"
    assert config.resolve(config.read_config(tmp_path))["ltm.index_inject"] == (False, "default")
    (tmp_path / "settings.json").write_text(json.dumps({"ltm": {"index_inject": True}}))
    assert config.resolve(config.read_config(tmp_path))["ltm.index_inject"] == (True, "file")


@pytest.mark.parametrize(("key", "default"), [
    ("session.compact", True), ("session.compact_ctx_tokens", 100000), ("session.compact_timeout", 300),
], ids=["compact", "compact_ctx_tokens", "compact_timeout"])
def test_the_session_compaction_defaults(key, default):
    assert key in config.defaults(), f"the setting {key} does not exist yet"
    assert config.defaults()[key] == default


@pytest.mark.parametrize(("key", "bad"), [
    ("session.compact", "yes"), ("session.compact", 1), ("session.compact_ctx_tokens", 1.5),
    ("session.compact_ctx_tokens", "100000"), ("session.compact_timeout", "soon"),
], ids=["compact-str", "compact-int", "tokens-float", "tokens-str", "timeout-str"])
def test_the_session_compaction_settings_refuse_the_wrong_type(key, bad):
    assert key in config.defaults(), f"the setting {key} does not exist yet"
    with pytest.raises(ValueError):
        config.check_config_changes({key: bad})
