import json
import os
import threading
import urllib.error
import urllib.request

import numpy as np
import pytest

from blast import BlastEngine, EmbeddingUnavailable, LocalEmbedder, RemoteEmbedder
from blast import embeddings
from blast.server import MAX_TEXTS
from fakes import BrokenEmbedder, FakeEmbedder, SlowEmbedder


@pytest.fixture
def server(start_server):
    return start_server(FakeEmbedder("served-model"))


def _post(url, raw: bytes, ctype="application/json"):
    req = urllib.request.Request(url + "/embed", data=raw, headers={"Content-Type": ctype})
    try:
        with embeddings._DIRECT.open(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_health(server, tmp_path):
    assert RemoteEmbedder(server.url).health() == {
        "status": "ok", "model": "served-model", "dim": 64, "blast_home": str(tmp_path),
    }


def test_no_embed_mode(start_server):
    srv = start_server(None)
    with pytest.raises(EmbeddingUnavailable, match="503"):
        RemoteEmbedder(srv.url).health()
    status, body = _post(srv.url, b'{"texts": ["x"]}')
    assert status == 503 and "error" in body


def test_auto_skips_server_without_model(monkeypatch, start_server):
    monkeypatch.delenv("BLAST_EMBED_URL", raising=False)
    monkeypatch.setattr(embeddings, "DEFAULT_URL", start_server(None).url)
    assert isinstance(embeddings.default_embedder(), LocalEmbedder)


def test_dashboard_serves_while_model_loads(start_server):
    slow = SlowEmbedder()
    srv = start_server(slow, wait=False)
    health = RemoteEmbedder(srv.url).health(timeout=1)
    assert (health["status"], health["model"], health["dim"]) == ("loading", "slow-model", None)
    with embeddings._DIRECT.open(srv.url + "/api/state", timeout=1) as r:
        assert r.status == 200

    result = {}
    t = threading.Thread(target=lambda: result.update(vec=RemoteEmbedder(srv.url).encode(["hello"])))
    t.start()
    t.join(0.3)
    assert t.is_alive()  # /embed waits for the load instead of failing
    slow.release()
    t.join(5)
    assert result["vec"].shape == (1, 64)
    assert RemoteEmbedder(srv.url).health()["status"] == "ok"


def test_auto_picks_server_while_loading(monkeypatch, start_server):
    slow = SlowEmbedder()
    srv = start_server(slow, wait=False)
    monkeypatch.delenv("BLAST_EMBED_URL", raising=False)
    monkeypatch.setattr(embeddings, "DEFAULT_URL", srv.url)
    try:
        assert isinstance(embeddings.default_embedder(), RemoteEmbedder)  # don't load a 2nd copy
    finally:
        slow.release()


def test_failed_model_load_keeps_dashboard(start_server, monkeypatch):
    srv = start_server(BrokenEmbedder())
    status, body = _post(srv.url, b'{"texts": ["x"]}')
    assert status == 503 and "not in the local cache" in body["error"]
    with pytest.raises(EmbeddingUnavailable, match="503"):
        RemoteEmbedder(srv.url).health()
    with embeddings._DIRECT.open(srv.url + "/api/state", timeout=1) as r:
        assert r.status == 200
    monkeypatch.delenv("BLAST_EMBED_URL", raising=False)
    monkeypatch.setattr(embeddings, "DEFAULT_URL", srv.url)
    assert isinstance(embeddings.default_embedder(), LocalEmbedder)


def test_requires_json_content_type(server):
    status, body = _post(server.url, b'{"texts": ["x"]}', ctype="text/plain")
    assert status == 415 and "error" in body


def test_remote_matches_local_vectors(server):
    texts = ["tensor alignment", "camera timeout", ""]
    remote = RemoteEmbedder(server.url)
    assert remote.model_id == "served-model"
    np.testing.assert_allclose(remote.encode(texts), FakeEmbedder().encode(texts), atol=1e-6)


def test_engine_over_server(server, tmp_path):
    engine = BlastEngine(str(tmp_path), embedder=RemoteEmbedder(server.url), project="")
    engine.push_event("tensor alignment must be 64 bytes")
    engine.push_event("grpc port 8443")
    top = engine.query_events("tensor alignment", top_k=1)[0]
    assert top["summary"] == "tensor alignment must be 64 bytes"


def test_concurrent_clients(server):
    remote = RemoteEmbedder(server.url)
    errors = []

    def work(i):
        try:
            assert remote.encode([f"text {i}"] * 4).shape == (4, 64)
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


@pytest.mark.parametrize(
    "raw,code",
    [
        (b"not json", 400),
        (b'{"nope": 1}', 400),
        (b'{"texts": "not a list"}', 400),
        (b'{"texts": [1, 2]}', 400),
        (json.dumps({"texts": ["x"] * (MAX_TEXTS + 1)}).encode(), 413),
    ],
)
def test_bad_requests(server, raw, code):
    status, body = _post(server.url, raw)
    assert status == code and "error" in body


def test_unknown_path(server):
    with pytest.raises(EmbeddingUnavailable, match="404"):
        RemoteEmbedder(server.url)._request("/nope")


def test_backend_failure_returns_503(server, monkeypatch):
    def broken(texts):
        raise EmbeddingUnavailable("model gone")

    monkeypatch.setattr(server.embedder, "encode", broken)
    with pytest.raises(EmbeddingUnavailable, match="503"):
        RemoteEmbedder(server.url).encode(["x"])


def test_unreachable_server_raises():
    remote = RemoteEmbedder("http://127.0.0.1:9", timeout=1)  # discard port: nothing listens
    with pytest.raises(EmbeddingUnavailable, match="unreachable"):
        remote.encode(["x"])


class TestDefaultEmbedder:
    def test_env_local(self, monkeypatch):
        monkeypatch.setenv("BLAST_EMBED_URL", "local")
        assert isinstance(embeddings.default_embedder(), LocalEmbedder)

    def test_env_url_is_strict(self, monkeypatch):
        monkeypatch.setenv("BLAST_EMBED_URL", "http://127.0.0.1:9")
        emb = embeddings.default_embedder()
        assert isinstance(emb, RemoteEmbedder)  # no silent fallback
        with pytest.raises(EmbeddingUnavailable):
            emb.encode(["x"])

    def test_auto_uses_running_server(self, monkeypatch, server):
        monkeypatch.delenv("BLAST_EMBED_URL", raising=False)
        monkeypatch.setattr(embeddings, "DEFAULT_URL", server.url)
        emb = embeddings.default_embedder()
        assert isinstance(emb, RemoteEmbedder) and emb.model_id == "served-model"

    def test_auto_falls_back_to_local(self, monkeypatch):
        monkeypatch.delenv("BLAST_EMBED_URL", raising=False)
        monkeypatch.setattr(embeddings, "DEFAULT_URL", "http://127.0.0.1:9")
        assert isinstance(embeddings.default_embedder(), LocalEmbedder)


# -- /api/settings ----------------------------------------------------------------------------

def _settings(url, body=None, *, path="/api/settings"):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url + path, data=data, headers={"Content-Type": "application/json"})
    try:
        with embeddings._DIRECT.open(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_project_language_settings_share_the_cli_config(server, tmp_path, capsys):
    from blast.cli import main
    from blast.setup.projects import init_project

    init_project(tmp_path, "demo", roots=[])
    init_project(tmp_path, "other", roots=[])
    cli = ["--home", str(tmp_path), "--project", "demo", "set"]
    path = "/api/projects/config?project=demo"
    def response(project):
        return {"project": project, "file": str(tmp_path / "projects" / project / "project.json"),
                "models": {}, "efforts": {}}

    demo, other = response("demo"), response("other")
    assert _settings(server.url, path=path) == (200, {**demo, "lang": None})
    assert main(cli + ["--lang", "English"]) == 0
    capsys.readouterr()
    assert _settings(server.url, path=path) == (200, {**demo, "lang": "English"})
    assert _settings(server.url, {"lang": False}, path=path)[0] == 400
    assert _settings(server.url, {"lang": " 简体中文 "}, path=path) == (200, {**demo, "lang": "简体中文"})
    assert main(cli + ["--project", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["lang"] == "简体中文"
    assert _settings(server.url, path="/api/projects/config?project=other") == (200, {**other, "lang": None})
    assert _settings(server.url, {"lang": None}, path=path) == (200, {**demo, "lang": None})
    assert main(cli + ["--max-running", "2"]) == 0
    assert _settings(server.url, path=path)[1]["max_running"] == 2
    assert _settings(server.url, {"max_running": False, "lang": "de"}, path=path)[0] == 400
    assert _settings(server.url, {"max_running": None}, path=path)[1] == {**demo, "lang": None}
    patch = {"models": {"planner": "sonnet"}, "efforts": {"planner": "high"}, "max_running": 3}
    assert _settings(server.url, patch, path=path) == (200, {**demo, "lang": None, **patch})
    assert _settings(server.url, {"lang": "en", "efforts": {"planner": "oops"}}, path=path)[0] == 400
    assert _settings(server.url, path=path)[1] == {**demo, "lang": None, **patch}
    assert _settings(server.url, {"efforts": {"planner": None}}, path=path)[1]["efforts"] == {}
    assert _settings(server.url, path="/api/projects/config?project=other")[1] == {**other, "lang": None}


def test_the_project_reviewer_takes_a_codex_srt_model_by_cli_and_http(server, tmp_path, capsys):
    from blast.cli import main
    from blast.setup.projects import init_project

    init_project(tmp_path, "demo", roots=[])
    cli = ["--home", str(tmp_path), "--project", "demo", "set"]
    path = "/api/projects/config?project=demo"
    name = "codex:gpt-6.2-astra"

    def reviewer_model():
        return _row(_settings(server.url)[1], "roles.reviewer.model")

    before = reviewer_model()
    assert before["value"] == "opus"
    assert [c for c in before["choices"] if c not in (name, "codex:gpt-6.2-sol")] == [
        "haiku", "sonnet", "opus", "codex", "copilot"]
    assert all(not c.startswith("codex-srt") for k in _settings(server.url)[1]["keys"]
               if k["key"] != "roles.reviewer.model" for c in k.get("choices") or ())

    assert main(cli + ["--model", f"reviewer={name}"]) == 0
    assert _settings(server.url, path=path)[1]["models"] == {"reviewer": name}
    capsys.readouterr()
    assert main(cli + ["--project", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["models"] == {"reviewer": name}
    assert main(cli + ["--model", "reviewer="]) == 0
    assert _settings(server.url, path=path)[1]["models"] == {}
    assert reviewer_model() == before

    assert _settings(server.url, {"models": {"reviewer": name}}, path=path)[1]["models"] == {"reviewer": name}
    assert _settings(server.url, path=path)[1]["models"] == {"reviewer": name}
    for role in ("implementer", "tester"):  # no codex base: neither takes a codex:<model>
        status, body = _settings(server.url, {"models": {role: name}}, path=path)
        assert status == 400 and f"role '{role}' runs on" in body["error"] and name in body["error"], role
        capsys.readouterr()
        assert main(cli + ["--model", f"{role}={name}"]) != 0, role
        assert f"role '{role}' runs on" in capsys.readouterr().err, role
    assert _settings(server.url, {"models": {"reviewer": None}}, path=path)[1]["models"] == {}
    assert reviewer_model() == before

    # a role derived from the reviewer inherits its codex models; isolation is a field, not a name
    role = tmp_path / "derived" / ".blast" / "roles" / "auditor" / "role.yaml"
    role.parent.mkdir(parents=True)
    role.write_text("schema: role.blast/v1\nname: auditor\nextends: reviewer\n")
    init_project(tmp_path, "derived", roots=[str(tmp_path / "derived")])
    path = "/api/projects/config?project=derived"
    fleet = _settings(server.url, path="/api/projects/fleet?project=derived")[1]["fleet"]
    assert "auditor" in fleet["roles"]
    assert all(not m.startswith("codex-srt") for m in fleet["roles"]["auditor"]["models"])
    assert name in fleet["roles"]["auditor"]["models"]
    status, body = _settings(server.url, {"models": {"auditor": name}}, path=path)
    assert status == 200, body
    assert _settings(server.url, path=path)[1]["models"] == {"auditor": name}


def _row(view, key):
    return next(k for k in view["keys"] if k["key"] == key)


def _live_server_json(home, **info):
    import os
    import time
    (home / "server.json").write_text(json.dumps({"pid": os.getpid(), "started": time.time(),
                                                  "heartbeat": time.time(), "agents": True, "info": info}))


def test_get_settings_shape_and_defaults(server, tmp_path):
    status, view = _settings(server.url)
    assert status == 200 and view["file"] == str(tmp_path / "settings.json")
    assert view["server"]["running"] is False
    row = _row(view, "roles.explorer.model")
    assert row == {"key": "roles.explorer.model", "label": "explorer model", "value": "sonnet", "default": "sonnet",
                   "source": "default", "editable": True, "effect": "next run",
                   "choices": row["choices"]} and "opus" in row["choices"]
    t = _row(view, "roles.explorer.timeout")
    assert (t["min"], t["max"], t["value"]) == (60, 7200, 900.0)
    assert _row(view, "new_task.max_cost_usd")["effect"] == "next declare"


def test_global_settings_cannot_be_written_from_dashboard(server, tmp_path):
    assert _settings(server.url, {"changes": {"max_attempts": 5}})[0] == 404
    assert not (tmp_path / "settings.json").exists()


def test_a_key_a_flag_pins_is_shown_read_only(server, tmp_path):
    _live_server_json(tmp_path, pinned={"roles.explorer.model": "haiku"},
                      readonly=[{"key": "server.port", "label": "port", "value": 8765, "source": "flag",
                                 "editable": False, "effect": "restart", "hint": ""}])
    status, view = _settings(server.url)
    row = _row(view, "roles.explorer.model")
    assert view["server"]["running"] is True
    assert (row["value"], row["source"], row["editable"], row["flag"]) == ("haiku", "flag", False, "--explorer-model")
    assert _row(view, "server.port")["editable"] is False


def test_a_stale_server_json_reports_not_running_and_its_pins_do_not_apply(server, tmp_path):
    import os
    (tmp_path / "server.json").write_text(json.dumps({"pid": os.getpid(), "started": 1.0, "heartbeat": 1.0, "agents": True,
                                                      "info": {"pinned": {"roles.explorer.model": "haiku"}}}))
    status, view = _settings(server.url)
    assert view["server"]["running"] is False and view["server"]["stale"] is True
    assert _row(view, "roles.explorer.model")["source"] == "default"


# -- /api/state: a planner blocked by exhausted retries (docs/design/blocked-item-report.md §3) --

T5_ERROR = ("API Error: 502 blast learn proxy: upstream: <urlopen error [Errno 61] Connection refused>. This is a "
            "server-side issue, usually temporary — try again in a moment. If it persists, check your inference "
            "gateway (127.0.0.1:58321).")


def _blocked_planner_home(tmp_path):
    """A project whose task t1 has planner@init blocked by the harness after three failed runs."""
    from blast.core.items import Item, RoleTraits
    from blast.setup.projects import init_project
    from blast.harness.admit import failed_item_reason
    from fakes import bound_engine

    init_project(tmp_path, "alpha")
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder(), project="alpha")
    eng.declare_task(None, title="Gateway down")
    tid = "t1"  # the project's first task
    eng.add_items(tid, [Item("planner@init", "Plan the task", "planner")],
                  roles={"planner": RoleTraits(directs="planned")}, from_handler=True)
    runs = [{"action": "ITEM", "key": "planner@init", "role": "planner"}]
    for i in range(3):
        runs += [{"action": "AGENT_STARTED", "kind": "event", "id": f"r{i}", "item": "planner@init", "role": "planner"},
                 {"action": "AGENT_FINISHED", "kind": "event", "started": f"r{i}", "outcome": "error",
                  "data": {"result": T5_ERROR}}]
    eng.block_item(tid, "planner@init", failed_item_reason(runs, "planner@init", 3), author="blast")
    return tid


def test_state_shows_a_blocked_planner_task_as_open_with_its_error(start_server, tmp_path):
    tid = _blocked_planner_home(tmp_path)
    srv = start_server(None, home=tmp_path)
    with embeddings._DIRECT.open(srv.url + "/api/state?project=alpha", timeout=5) as r:
        [t] = [t for t in json.loads(r.read())["tasks"] if t["id"] == tid]
    assert t["run"] != "closed" and t["blocked"] == ["planner@init"] and t["waiting_on_person"] == []
    [it] = t["items"]
    assert it["state"] == "blocked"
    assert it["result"] == "API Error: 502 blast learn proxy: upstream: <urlopen error [Errno 61] Connection refused>"
    assert it["result_points"][0] == "Retries exhausted after 3 attempts"
    assert T5_ERROR in " ".join(it["result_points"])  # the run output, whole
@pytest.mark.parametrize("scheduler", [False, True])
def test_state_says_whether_agents_run_and_whether_a_task_is_a_flow(start_server, tmp_path, scheduler):
    from types import SimpleNamespace
    srv, _ = _task_server(start_server, tmp_path)
    if scheduler:
        srv.scheduler = SimpleNamespace(specs={}, poke=lambda: None)
    with embeddings._DIRECT.open(srv.url + "/api/state", timeout=5) as r:
        [t] = json.loads(r.read())["tasks"]
    assert t["scheduler"] is scheduler and t["flow"] is None


def _task_server(start_server, tmp_path, **declare):
    from fakes import bound_engine
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    eng.declare_task(None, **{"title": "Pick a cache", "goal": "land one", **declare})
    return start_server(FakeEmbedder("served-model")), eng


def _api(srv, path, body):
    req = urllib.request.Request(srv.url + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with embeddings._DIRECT.open(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_post_tasks_message_makes_the_planner_and_queues_the_message(start_server, tmp_path):
    srv, eng = _task_server(start_server, tmp_path)
    code, res = _api(srv, "/api/tasks/message", {"task": "t1", "text": "Plan the cache.\nUse 8080.", "refs": ["t1#1"]})
    assert code == 200 and res["status"] == "ok", res
    entries = eng.get_blackboard_state()["tasks"]["t1"]["entries"]
    reply = next(e for e in entries if e["id"] == res["id"])
    assert (reply["action"], reply["key"], reply["author"]) == ("ITEM", "planner@1", "human")
    assert reply["key"] == res["item"]
    assert reply["input_prompt"] == "Plan the cache.\nUse 8080."
    assert reply["why"]["kind"] == "message" and reply["refs"][0]["value"] == "t1#1"
    assert not any(e["action"] == "HUMAN_REPLY" for e in entries)
    code, second = _api(srv, "/api/tasks/message",
                        {"task": "t1", "text": "again", "fresh": True, "reply_to": res["id"]})
    assert code == 200 and second["item"] == "planner@2"
    turn = next(e for e in eng.get_blackboard_state("t1")["entries"] if e["id"] == second["id"])
    assert turn["why"]["fresh"] is True and turn["why"]["reply_to"] == res["id"]


def test_post_tasks_message_stores_an_explicit_decision_flag(start_server, tmp_path):
    srv, eng = _task_server(start_server, tmp_path)
    code, res = _api(srv, "/api/tasks/message", {"task": "t1", "text": "Pick A or B.", "decision": True})
    assert code == 200 and res["status"] == "ok", res
    turn = next(e for e in eng.get_blackboard_state("t1")["entries"] if e["id"] == res["id"])
    assert turn["why"]["decision"] is True
    code, res = _api(srv, "/api/tasks/message", {"task": "t1", "text": "Plain."})
    assert code == 200, res
    turn = next(e for e in eng.get_blackboard_state("t1")["entries"] if e["id"] == res["id"])
    assert "decision" not in turn["why"]


def test_post_tasks_message_refuses_a_non_boolean_decision(start_server, tmp_path):
    srv, eng = _task_server(start_server, tmp_path)
    code, res = _api(srv, "/api/tasks/message", {"task": "t1", "text": "x", "decision": "yes"})
    assert code == 400, res
    assert not any(e.get("why", {}).get("decision") for e in eng.get_blackboard_state("t1")["entries"])


def test_direct_reply_targets_new_director_turn_and_explicit_comment_stays_local(start_server, tmp_path):
    srv, eng = _task_server(start_server, tmp_path)
    code, first = _api(srv, "/api/items/reply", {"task": "t1", "item": "planner", "summary": "First"})
    assert code == 200 and first["item"] == "planner@1"
    body = {"task": "t1", "item": first["item"], "summary": "Next", "reply_to": first["id"]}
    code, second = _api(srv, "/api/items/reply", body)
    assert code == 200 and second["item"] == "planner@2"
    assert second["entry"]["why"]["reply_to"] == first["id"]
    code, comment = _api(srv, "/api/items/reply", {**body, "mode": "comment"})
    assert code == 200 and comment["entry"]["action"] == "HUMAN_REPLY"
    assert comment["entry"]["item"] == first["item"] and comment["entry"]["open"]
    assert len([r for r in eng.get_blackboard_state("t1")["entries"] if r["action"] == "ITEM"]) == 2


def test_post_tasks_message_refuses_bad_input(start_server, tmp_path):
    srv, _ = _task_server(start_server, tmp_path)
    invalid_requests = [
        ({"task": "t1"}, 400), ({"task": "t1", "text": "  "}, 400), ({"task": "t1", "text": "x", "fresh": "yes"}, 400),
        ({"task": "t1", "text": "x", "refs": "t1"}, 400), ({"task": "t9", "text": "x"}, 404),
    ]
    for body, code in invalid_requests:
        assert _api(srv, "/api/tasks/message", body)[0] == code, body


def test_post_tasks_message_to_a_paused_task_is_409(start_server, tmp_path):
    srv, eng = _task_server(start_server, tmp_path)
    eng.set_task_settings("t1", {"run": "paused"})
    code, res = _api(srv, "/api/tasks/message", {"task": "t1", "text": "hello"})
    assert code == 409 and "paused" in res["error"]


def test_post_tasks_message_side_close_is_a_structured_close_request(start_server, tmp_path):
    srv, eng = _task_server(start_server, tmp_path)
    code, res = _api(srv, "/api/tasks/message", {"task": "t1", "text": "Wrap it up.", "side": "close"})
    assert code == 200 and res["status"] == "ok", res
    reply = next(e for e in eng.get_blackboard_state()["tasks"]["t1"]["entries"] if e["id"] == res["id"])
    assert (reply["action"], reply["why"]["side"]) == ("ITEM", "close")
    with embeddings._DIRECT.open(srv.url + "/api/state", timeout=5) as r:
        [t] = json.loads(r.read())["tasks"]
    assert t["closing"] is True


def test_post_tasks_message_refuses_an_unknown_side(start_server, tmp_path):
    srv, eng = _task_server(start_server, tmp_path)
    code, _ = _api(srv, "/api/tasks/message", {"task": "t1", "text": "x", "side": "cancel"})
    assert code == 400
    assert not any(e.get("side") for e in eng.get_blackboard_state()["tasks"]["t1"]["entries"])


def test_post_tasks_config_sets_the_director_and_ignores_auto(start_server, tmp_path):
    srv, eng = _task_server(start_server, tmp_path)
    assert _api(srv, "/api/tasks/config", {"task": "t1", "director": "none"})[0] == 200
    assert eng.get_blackboard_state()["tasks"]["t1"]["director"] == "none"
    assert _api(srv, "/api/tasks/config", {"task": "t1", "director": "none"})[0] == 400  # no change
    assert _api(srv, "/api/tasks/config", {"task": "t1", "director": "boss"})[0] == 400
    assert _api(srv, "/api/tasks/config", {"task": "t1", "auto": True})[0] == 400  # gone: nothing to change
    assert "auto" not in eng.get_blackboard_state()["tasks"]["t1"]


# -- _budget_finding unit tests ----------------------------------------------------------------

from blast.core.items import item_state
from blast.server import _budget_finding


def test_budget_finding_at_80pct_with_open_items():
    t = {"id": "t1", "run": "running", "max_cost_usd": 5.0,
         "runs": [{"cost_usd": 4.0, "active": False}],
         "items": [{"key": "impl", "state": "open"}]}
    f = _budget_finding(t)
    assert f is not None
    assert (f["kind"], f["source"]) == ("budget_high", "harness")
    assert f["severity"] == "warn"
    assert f["id"] == "budget_high:t1:5"
    assert f["turn_id"] == "budget_high:t1:5"
    assert f["spent_usd"] == 4.0
    assert f["max_cost_usd"] == 5.0


def test_budget_finding_becomes_problem_when_over_cap():
    t = {"id": "t1", "run": "running", "max_cost_usd": 5.0,
         "runs": [{"cost_usd": 5.1}],
         "items": [{"key": "impl", "state": "open"}]}
    assert _budget_finding(t)["severity"] == "problem"


def test_no_budget_finding_when_all_items_done_or_dropped():
    t = {"id": "t1", "run": "running", "max_cost_usd": 5.0,
         "runs": [{"cost_usd": 4.5}],
         "items": [{"key": "impl", "state": "done"}, {"key": "review", "state": "dropped"}]}
    assert _budget_finding(t) is None


def test_no_budget_finding_below_80pct_threshold():
    t = {"id": "t1", "run": "running", "max_cost_usd": 5.0,
         "runs": [{"cost_usd": 2.0}],
         "items": [{"key": "impl", "state": "open"}]}
    assert _budget_finding(t) is None


def test_no_budget_finding_when_task_closed():
    t = {"id": "t1", "run": "closed", "max_cost_usd": 5.0,
         "runs": [{"cost_usd": 4.5}],
         "items": [{"key": "impl", "state": "open"}]}
    assert _budget_finding(t) is None


def test_budget_finding_id_includes_cap():
    t = {"id": "t42", "run": "running", "max_cost_usd": 10.0,
         "runs": [{"cost_usd": 9.0}],
         "items": [{"key": "impl", "state": "open"}]}
    f = _budget_finding(t)
    assert f is not None
    assert "10" in f["id"]


def test_budget_finding_cost_usd_as_int():
    t = {"id": "t1", "run": "running", "max_cost_usd": 5,  # int cap
         "runs": [{"cost_usd": 4}],                         # int cost
         "items": [{"key": "impl", "state": "open"}]}
    f = _budget_finding(t)
    assert f is not None
    assert f["spent_usd"] == 4.0


def test_budget_finding_skips_none_cost_runs():
    t = {"id": "t1", "run": "running", "max_cost_usd": 5.0,
         "runs": [{"cost_usd": None}, {"cost_usd": 4.5}],
         "items": [{"key": "impl", "state": "open"}]}
    f = _budget_finding(t)
    assert f is not None and f["spent_usd"] == 4.5


# -- BUDGET_LIMITED auto-resume ---------------------------------------------------------------

def _budget_limited(start_server, tmp_path, cap=5.0, **declare):
    """A server over one task closed BUDGET_LIMITED, its finished run costing $6 of a `cap` (default $5)."""
    from blast.setup.projects import init_project
    from fakes import bound_engine

    init_project(tmp_path, "demo")
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder(), project="demo")
    eng.declare_task(None, title="Budget task", max_cost_usd=cap, **declare)
    run = eng.start_run("t1", "planner", lambda t, ts: {"pid": os.getpid(), "session_id": "s1"}, timeout=60)
    eng.finish_run("t1", run["id"], "ok", cost_usd=6.0)
    eng.resolve_task("t1", "Over budget.", outcome="BUDGET_LIMITED", author="agent")
    return start_server(FakeEmbedder("served-model"), home=tmp_path), eng


def _wake_turns(eng):
    return [e for e in eng.get_blackboard_state("t1")["entries"]
            if e.get("action") == "ITEM" and (e.get("why") or {}).get("kind") == "message"]


def test_raised_cap_resumes_budget_limited_task_and_wakes_planner(start_server, tmp_path):
    srv, eng = _budget_limited(start_server, tmp_path)
    code, res = _api(srv, "/api/tasks/config", {"task": "t1", "max_cost_usd": 20.0})
    assert code == 200, res
    t = eng.get_blackboard_state("t1")
    assert (t["run"], t.get("outcome"), t["max_cost_usd"]) == ("running", None, 20.0)
    [turn] = _wake_turns(eng)
    assert turn["role"] == "planner" and "$20" in turn["input_prompt"]
    assert item_state(t, turn["key"]) == "ready"  # the scheduler starts it on its next scan


def test_a_raised_cap_sent_with_a_resume_wakes_the_planner_once(start_server, tmp_path):
    srv, eng = _budget_limited(start_server, tmp_path)
    code, res = _api(srv, "/api/tasks/config", {"task": "t1", "max_cost_usd": 20.0, "state": "resume"})
    assert code == 200, res
    t = eng.get_blackboard_state("t1")
    assert (t["run"], t.get("outcome"), t["max_cost_usd"]) == ("running", None, 20.0)
    [turn] = _wake_turns(eng)
    assert turn["role"] == "planner" and item_state(t, turn["key"]) == "ready"


def test_a_resume_alone_wakes_a_budget_limited_task_whose_cap_already_clears_its_spend(start_server, tmp_path):
    srv, eng = _budget_limited(start_server, tmp_path, cap=20.0)
    code, res = _api(srv, "/api/tasks/config", {"task": "t1", "state": "resume"})
    assert code == 200, res
    t = eng.get_blackboard_state("t1")
    assert (t["run"], t.get("outcome")) == ("running", None)
    [turn] = _wake_turns(eng)
    assert turn["role"] == "planner" and item_state(t, turn["key"]) == "ready"


def test_cap_still_under_spend_leaves_the_task_closed(start_server, tmp_path):
    srv, eng = _budget_limited(start_server, tmp_path)
    code, res = _api(srv, "/api/tasks/config", {"task": "t1", "max_cost_usd": 5.5})
    assert code == 200, res
    assert eng.get_blackboard_state("t1")["run"] == "closed"
    assert _wake_turns(eng) == []


@pytest.mark.parametrize("fail", [None, "no answer within 30s"])
def test_post_tasks_commit_draft(start_server, tmp_path, fail):
    from blast.pipeline.engines import EngineError, FunctionEngine

    def answer(system, prompt):
        if fail:
            raise EngineError(fail)
        return "```\nDraft subject\n\nWhat changed.\n```"

    srv, eng = _task_server(start_server, tmp_path, goal="First paragraph.\n\nSecond paragraph.")
    srv.draft_engine = FunctionEngine(answer)
    before = len(eng.get_blackboard_state()["tasks"]["t1"]["entries"])
    code, res = _api(srv, "/api/tasks/commit-draft", {"task": "t1"})
    assert code == 200, res
    prompt = srv.draft_engine.calls[0]["prompt"]
    assert "First paragraph." in prompt and "Second paragraph." not in prompt
    if fail:
        assert res["source"] == "template" and res["error"] == fail and res["message"].startswith("t1: ")
    else:
        assert res["source"] == "llm" and "error" not in res
        assert res["message"] == "t1: Draft subject\n\nWhat changed."
    assert len(eng.get_blackboard_state()["tasks"]["t1"]["entries"]) == before


def test_post_tasks_commit_draft_without_a_director_uses_the_template(start_server, tmp_path):
    from blast.pipeline.engines import FunctionEngine
    srv, eng = _task_server(start_server, tmp_path)
    eng.set_task_settings("t1", {"director": "none"})
    srv.draft_engine = FunctionEngine(lambda system, prompt: "unused")
    code, res = _api(srv, "/api/tasks/commit-draft", {"task": "t1"})
    assert code == 200 and res["source"] == "template" and res["message"].startswith("t1: "), res
    assert not srv.draft_engine.calls
    assert _api(srv, "/api/tasks/commit-draft", {"task": "t9"})[0] in (400, 404)


def test_post_tasks_commit_and_merge_worktree_end_to_end(start_server, tmp_path):
    import subprocess
    from blast.core import BlastEngine
    from blast.setup.projects import init_project
    from blast.policy import PermissionSnapshot
    from blast.harness.worktree import ensure_worktree
    from policy_helpers import preset_lists, preset_policy

    assert "mcp__blast__board" in preset_lists("director")[1]
    assert {"commit", "merge"} <= set(preset_policy("director").board_ops)

    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True)
    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "a.txt").write_text("base\n")
    git("add", "a.txt")
    git("commit", "-m", "init")

    home = tmp_path
    init_project(home, "p", roots=[str(repo)])
    eng = BlastEngine(home, project="p")
    eng.declare_task("t1", title="Add feature", worktree=True)
    wt = ensure_worktree(str(repo), "t1")
    (wt / "a.txt").write_text("base\nfeature\n")

    srv = start_server(FakeEmbedder("served-model"))
    get_json = lambda path: json.loads(embeddings._DIRECT.open(srv.url + path, timeout=5).read())
    # Before commit: /api/diff reports dirty working tree
    d0 = get_json("/api/diff?project=p&task=t1")
    assert d0["dirty"] is True and d0["uncommitted"] == 1 and d0["ahead"] == 0
    # Commit inside the worktree
    code, res = _api(srv, "/api/tasks/commit", {"project": "p", "task": "t1", "message": "Add feature line"})
    assert code == 200 and res["status"] == "ok" and res["branch"] == "blast/t1", res
    # After commit: /api/diff reports clean working tree and 1 commit ahead of main
    d1 = get_json("/api/diff?project=p&task=t1")
    assert d1["dirty"] is False and d1["uncommitted"] == 0 and d1["ahead"] == 1 and d1["head"] == res["commit"]
    # Clean tree refuses a second commit
    code2, res2 = _api(srv, "/api/tasks/commit", {"project": "p", "task": "t1"})
    assert code2 == 400 and "clean" in res2["error"]
    # Dirty main checkout refuses merge
    (repo / "dirty.txt").write_text("wip\n")
    code3, res3 = _api(srv, "/api/tasks/merge", {"project": "p", "task": "t1"})
    assert code3 == 400 and "uncommitted" in res3["error"]
    (repo / "dirty.txt").unlink()
    # Clean main checkout merges cleanly, records merge on the board, and removes worktree
    code4, res4 = _api(srv, "/api/tasks/merge", {"project": "p", "task": "t1"})
    assert code4 == 200 and res4["status"] == "ok" and res4["worktree_removed"] is True, res4
    assert (repo / "a.txt").read_text() == "base\nfeature\n"
    assert not wt.exists()
    assert eng.get_blackboard_state()["tasks"]["t1"]["merge"]["commit"] == res4["commit"]


def test_api_items_report_accepts_declined_on_multi_question_human_card(tmp_path, start_server):
    from blast.agents.traits import default_role_traits
    from blast.setup.projects import init_project

    init_project(tmp_path, "p", roots=[str(tmp_path)])
    eng = BlastEngine(tmp_path, project="p")
    eng.declare_task("t1", title="Decline test")
    eng.add_items("t1", [{
        "key": "ask-multi", "title": "Questions", "role": "human", "next": "done",
        "form": {"fields": [
            {"name": "a", "type": "choice", "options": ["1", "2"], "required": True, "fill": "input"},
            {"name": "b", "type": "choice", "options": ["3", "4"], "required": True, "fill": "input"},
        ]},
    }], roles=default_role_traits(), author="human")
    srv = start_server(FakeEmbedder("served-model"))
    code, res = _api(srv, "/api/items/report", {"project": "p", "task": "t1", "item": "ask-multi", "declined": True})
    assert code == 200, res
    state = json.loads(embeddings._DIRECT.open(srv.url + "/api/state?project=p", timeout=5).read())
    ask_it = next(i for i in state["tasks"][0]["items"] if i["key"] == "ask-multi")
    assert ask_it["state"] == "done" and ask_it.get("declined") is True and ask_it["output_form"]["values"] == {}


def _get(srv, path):
    try:
        with embeddings._DIRECT.open(srv.url + path, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _memory_server(start_server, tmp_path, embedder=FakeEmbedder("served-model")):
    from fakes import TEST_PROJECT, bound_engine
    from blast.setup.projects import init_project
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    mine = [eng.push_memory(f"Rule {n}: keep the cache warm {n}.", category="decision", project_id=TEST_PROJECT,
                            tags=["cache"]) for n in range(2)]
    init_project(tmp_path, "other")
    theirs = eng.push_memory("Other project rule.", project_id="other")
    return start_server(embedder), TEST_PROJECT, mine, theirs


def test_memories_lists_only_the_projects_active_memories(start_server, tmp_path):
    srv, pid, mine, theirs = _memory_server(start_server, tmp_path)
    code, res = _get(srv, f"/api/memories?project={pid}")
    assert code == 200
    assert sorted(m["id"] for m in res["memories"]) == sorted(mine)
    assert res["memories"][0]["category"] == "decision" and res["memories"][0]["tags"] == ["cache"]
    assert res["memories"][0]["stale"] is None


def test_memories_retire_in_bulk_refuses_other_projects_ids(start_server, tmp_path):
    srv, pid, mine, theirs = _memory_server(start_server, tmp_path)
    code, res = _api(srv, f"/api/memories/retire?project={pid}", {"ids": [*mine, theirs], "reason": "outdated"})
    assert code == 200 and res["retired"] == mine and list(res["errors"]) == [theirs]
    assert _get(srv, f"/api/memories?project={pid}")[1]["memories"] == []
    assert [m["id"] for m in _get(srv, "/api/memories?project=other")[1]["memories"]] == [theirs]


def test_memories_replace_keeps_the_scope(start_server, tmp_path):
    srv, pid, mine, theirs = _memory_server(start_server, tmp_path)
    code, res = _api(srv, f"/api/memories/replace?project={pid}", {"id": mine[0], "summary": "Keep the cache cold."})
    assert code == 200 and res["replaced"] == mine[0]
    listed = {m["id"]: m for m in _get(srv, f"/api/memories?project={pid}")[1]["memories"]}
    assert set(listed) == {res["id"], mine[1]}
    assert listed[res["id"]]["summary"] == "Keep the cache cold." and listed[res["id"]]["tags"] == ["cache"]
    assert _api(srv, f"/api/memories/replace?project={pid}", {"id": theirs, "summary": "x"})[0] == 404


def test_memories_replace_needs_the_model(start_server, tmp_path):
    srv, pid, mine, _ = _memory_server(start_server, tmp_path, embedder=None)
    code, res = _api(srv, f"/api/memories/replace?project={pid}", {"id": mine[0], "summary": "x"})
    assert code == 503 and "--no-embed" in res["error"]


def test_memories_replace_anchors_the_new_memory_to_the_old_ones_repo_at_head(start_server, tmp_path):
    import subprocess
    from fakes import TEST_PROJECT, bound_engine
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q"], ["-c", "user.email=t@e", "-c", "user.name=T", "commit", "-q", "--allow-empty", "-m", "i"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    old = eng.push_memory("Old rule.", project_id=TEST_PROJECT,
                          payload={"source": {"repo": str(repo / ".worktrees" / "t3"), "commit": head, "task": "t3"}})
    srv = start_server(FakeEmbedder("served-model"))

    code, res = _api(srv, f"/api/memories/replace?project={TEST_PROJECT}", {"id": old, "summary": "New rule."})

    assert code == 200
    new = eng._get_fold_cache()["memories"][res["id"]]
    assert new["payload"]["source"] == {"repo": str(repo), "commit": head, "task": "t3"}


# -- Buddy ------------------------------------------------------------------------------------

def _state_task(srv, tid):
    with embeddings._DIRECT.open(srv.url + "/api/state", timeout=5) as r:
        return next(t for t in json.loads(r.read())["tasks"] if t["id"] == tid)


def _finding(srv, tid="t1", severity="problem"):
    from blast.agents import buddy
    from blast.setup.projects import load_project, list_projects
    project = load_project(srv.home, list_projects(srv.home)[0].id)
    return buddy.append_buddy_turn(project, tid, {"kind": "inspect", "answer": "a", "proposals": [],
                                                  "finding": {"severity": severity, "title": "Spec drifts"}})


@pytest.mark.parametrize("closed", [False, True])
def test_state_follows_buddy_findings_while_the_board_stays(start_server, tmp_path, closed):
    srv, eng = _task_server(start_server, tmp_path)
    if closed:
        eng.resolve_task("t1", "done", outcome="ABANDONED", author="human")
    assert _state_task(srv, "t1")["buddy_findings"] == []  # fills the fold cache
    board = eng.project.board_file("t1").read_bytes()
    turn = _finding(srv)
    [found] = _state_task(srv, "t1")["buddy_findings"]
    assert (found["turn_id"], found["severity"], found["title"]) == (turn["id"], "problem", "Spec drifts")
    body = {"task": "t1", "action": "dismiss", "turn_id": turn["id"]}
    assert _api(srv, "/api/tasks/buddy", body) == (200, {"status": "ok", "project": eng.project.id, "dismissed": True})
    assert _state_task(srv, "t1")["buddy_findings"] == []
    assert _api(srv, "/api/tasks/buddy", body)[1]["dismissed"] is False
    assert eng.project.board_file("t1").read_bytes() == board


def test_state_buddy_hint_goes_with_its_dismiss(start_server, tmp_path):
    srv, eng = _task_server(start_server, tmp_path)
    assert _state_task(srv, "t1")["buddy_hint"] is None  # fills the fold cache
    from blast.agents import buddy
    from blast.setup.projects import load_project
    turn = buddy.append_buddy_turn(load_project(srv.home, eng.project.id), "t1",
                                   {"kind": "inspect", "answer": "Start Phase B.", "proposals": []})
    hint = _state_task(srv, "t1")["buddy_hint"]
    assert (hint["source"], hint["turn_id"], hint["text"]) == ("patrol", turn["id"], "Start Phase B.")
    body = {"task": "t1", "action": "dismiss", "turn_id": turn["id"]}
    assert _api(srv, "/api/tasks/buddy", body)[1]["dismissed"] is True
    assert _state_task(srv, "t1")["buddy_hint"] is None


@pytest.mark.parametrize("body", [
    {"action": "dismiss"}, {"action": "dismiss", "turn_id": "b9"}, {"action": "check", "mode": "nope"},
    {"action": "other"},
    {"action": "check", "mode": ["inspect"]}, {"action": "check", "mode": {"a": 1}}, {"action": "check", "mode": []},
])
def test_post_tasks_buddy_refuses_bad_input(start_server, tmp_path, body):
    srv, _ = _task_server(start_server, tmp_path)
    assert _api(srv, "/api/tasks/buddy", {"task": "t1", **body})[0] == 400


@pytest.mark.parametrize("outcome,code", [("none", 200), ("done", 200), ("busy", 409), ("failed", 502)])
def test_post_tasks_buddy_check_runs_a_patrol(start_server, tmp_path, outcome, code):
    srv, _ = _task_server(start_server, tmp_path)
    asked = []

    def patrol(project, task, mode):
        asked.append((task, mode))
        if outcome == "done":
            _finding(srv)
        return outcome

    srv.buddy.patrol = patrol
    status, res = _api(srv, "/api/tasks/buddy", {"task": "t1", "action": "check"})
    assert status == code, res
    assert asked == [("t1", "inspect")]
    if code == 200:
        assert res["outcome"] == outcome and bool(res["turn"]) == (outcome == "done")


def test_post_tasks_buddy_check_has_no_silent_turn(start_server, tmp_path, monkeypatch):
    from blast.agents import buddy
    monkeypatch.setattr(buddy, "buddy_cwd", lambda *_: str(tmp_path))  # the test project has no root
    srv, _ = _task_server(start_server, tmp_path)
    prompts = []

    def run(cmd, cwd, env, timeout, cancel):
        prompts.append(cmd[cmd.index("-p") + 1])
        return json.dumps({"result": "A\n<buddy_silent/>", "session_id": "s", "total_cost_usd": 0.01}), "", 0

    srv.buddy.run = run
    status, res = _api(srv, "/api/tasks/buddy", {"task": "t1", "action": "check"})
    assert status == 200 and res["outcome"] == "done" and res["turn"]["kind"] == "inspect", res
    assert "<buddy_silent/>" not in prompts[0]


def test_post_tasks_declare_makes_a_draft_task(start_server, tmp_path):
    srv, eng = _task_server(start_server, tmp_path)
    code, res = _api(srv, "/api/tasks/declare", {"title": "Update bar.md", "goal": "as built",
                                                 "constraints": ["no code"], "refs": ["spec:docs/design/bar.md"]})
    assert code == 200 and res == {"status": "ok", "project": eng.project.id, "task": "t2"}, res
    t = _state_task(srv, "t2")
    assert (t["title"], t["run"]) == ("Update bar.md", "draft")
    created = eng.get_blackboard_state()["tasks"]["t2"]["entries"][0]
    assert (created["author"], created["constraints"], created["refs"]) == (
        "human", ["no code"], [{"type": "file", "value": "docs/design/bar.md", "relation": "spec"}])


def test_post_tasks_declare_gives_a_git_project_a_worktree(start_server, tmp_path):
    import subprocess
    from blast.setup.projects import init_project
    home, repo = tmp_path / "home", tmp_path / "repo"
    home.mkdir()
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    init_project(home, "p", roots=[str(repo)])
    srv = start_server(FakeEmbedder("served-model"), home=home)
    code, res = _api(srv, "/api/tasks/declare", {"project": "p", "title": "Follow up"})
    assert code == 200, res
    eng = BlastEngine(str(home), project="p")
    assert eng.get_blackboard_state()["tasks"][res["task"]]["entries"][0]["worktree"] is True


@pytest.mark.parametrize("body", [{}, {"title": " "}, {"title": "x", "constraints": "a"}, {"title": "x", "goal": 1}])
def test_post_tasks_declare_refuses_bad_input(start_server, tmp_path, body):
    srv, _ = _task_server(start_server, tmp_path)
    assert _api(srv, "/api/tasks/declare", body)[0] == 400


def test_bookmark_post_and_get_round_trip(start_server, tmp_path):
    from blast.agents import buddy
    from blast.setup.projects import load_project
    srv, eng = _task_server(start_server, tmp_path)
    project = load_project(srv.home, eng.project.id)
    turn = buddy.append_buddy_turn(project, "t1", {"kind": "chat", "question": "q", "answer": "a"})
    turn_id = "buddy:" + turn["id"]
    body = {"project": eng.project.id, "task": "t1", "turn_id": turn_id, "on": True}
    assert _api(srv, "/api/tasks/bookmarks", body) == (200, {"status": "ok", "bookmarked": True, "count": 1})
    assert _api(srv, "/api/tasks/bookmarks", body) == (200, {"status": "ok", "bookmarked": True, "count": 1})
    assert _get(srv, f"/api/tasks/bookmarks?project={eng.project.id}&task=t1") == (200, {"turns": [turn_id], "count": 1})
    off = {**body, "on": False}
    assert _api(srv, "/api/tasks/bookmarks", off) == (200, {"status": "ok", "bookmarked": False, "count": 0})
    assert _api(srv, "/api/tasks/bookmarks", off)[0] == 200  # repeat unbookmark is quiet
    assert _get(srv, f"/api/tasks/bookmarks?project={eng.project.id}&task=t1") == (200, {"turns": [], "count": 0})


def test_bookmark_refuses_unknown_task_and_bad_turn_ids(start_server, tmp_path):
    from blast.agents import buddy
    from blast.setup.projects import load_project
    srv, eng = _task_server(start_server, tmp_path)
    pid = eng.project.id
    turn = buddy.append_buddy_turn(load_project(srv.home, pid), "t1", {"kind": "chat", "question": "q", "answer": "a"})
    good = {"project": pid, "task": "t1", "turn_id": "buddy:" + turn["id"], "on": True}
    # the valid request must work first, so a missing route cannot pass the 404/400 checks below
    assert _api(srv, "/api/tasks/bookmarks", good)[0] == 200
    assert _api(srv, "/api/tasks/bookmarks", {**good, "task": "t9"})[0] == 404
    assert _get(srv, f"/api/tasks/bookmarks?project={pid}&task=t9")[0] == 404
    assert _api(srv, "/api/tasks/bookmarks", {"project": pid, "task": "t1", "on": True})[0] == 400
    assert _api(srv, "/api/tasks/bookmarks", {**good, "turn_id": turn["id"]})[0] == 400
    assert _api(srv, "/api/tasks/bookmarks", {**good, "turn_id": "x:" + turn["id"]})[0] == 400


def test_learn_with_a_broken_skill_exits_before_the_scheduler_and_leaves_no_server_json(tmp_path, monkeypatch):
    import shutil

    from blast import server as blast_server
    from blast.harness.scheduler import Scheduler
    from blast.pipeline.skill import BUILTIN_DIR

    skill = tmp_path / "pipelines" / "ltm"
    shutil.copytree(BUILTIN_DIR / "ltm", skill)
    (skill / "pipeline.yaml").write_text("name: [unclosed\n", encoding="utf-8")
    started = []
    monkeypatch.setattr(Scheduler, "start", lambda self, *a, **k: started.append(self))

    with pytest.raises(SystemExit) as refused:
        blast_server.main(["--home", str(tmp_path), "--learn", "--host", "127.0.0.1", "--port", "0",
                           "--no-embed", "--no-buddy", "--no-next-guess"])

    assert refused.value.code == 2
    assert started == [], "the scheduler must not start for a pipeline that cannot"
    assert not (tmp_path / "server.json").exists()


# -- the audit watcher runs only under --learn, and the server stops it on exit (feature) -------------

@pytest.mark.feature
@pytest.mark.parametrize("learn", [True, False])
def test_only_learn_starts_the_audit_watcher_and_the_server_stops_it_on_exit(tmp_path, monkeypatch, learn):
    import importlib

    from blast import server as blast_server
    from blast.harness.scheduler import Scheduler

    try:
        watcher_cls = importlib.import_module("blast.memory.audit_watch").AuditWatcher
    except (ImportError, AttributeError) as e:
        if learn:
            raise AssertionError(f"blast.memory.audit_watch.AuditWatcher does not exist yet ({e})") from None
        watcher_cls = None  # without --learn there is nothing to start, so the missing class is no failure

    events = []
    monkeypatch.setattr(Scheduler, "start", lambda self, *a, **k: self)
    monkeypatch.setattr(blast_server, "start_pipeline", lambda *a, **k: events.append("pipeline"))
    monkeypatch.setattr(blast_server.BlastServer, "serve_forever", lambda self, *a, **k: None)
    if watcher_cls is not None:
        monkeypatch.setattr(watcher_cls, "start", lambda self: events.append("watch-start") or self)
        monkeypatch.setattr(watcher_cls, "stop", lambda self, *a, **k: events.append("watch-stop"))
    argv = ["--home", str(tmp_path), "--host", "127.0.0.1", "--port", "0", "--no-embed", "--no-buddy",
            "--no-next-guess"]
    if learn:
        argv.append("--learn")

    blast_server.main(argv)

    if learn:
        assert events.count("watch-start") == 1, events
        assert events[-1] == "watch-stop", "the server stops the watcher when it exits"
    else:
        assert "watch-start" not in events, "without --learn no audit watcher starts"


# -- the board audit runs only under --board-audit (feature) -----------------------------------------

@pytest.mark.feature
@pytest.mark.parametrize("flag", [True, False])
def test_board_audit_is_off_by_default_and_the_server_stops_it_on_exit(tmp_path, monkeypatch, flag):
    from blast import server as blast_server
    from blast.harness.scheduler import Scheduler
    from blast.pipeline import BoardAudit

    events = []
    monkeypatch.setattr(Scheduler, "start", lambda self, *a, **k: self)
    monkeypatch.setattr(blast_server.BlastServer, "serve_forever", lambda self, *a, **k: None)
    monkeypatch.setattr(BoardAudit, "start", lambda self: events.append("start") or self)
    monkeypatch.setattr(BoardAudit, "stop", lambda self, *a, **k: events.append("stop"))
    assert blast_server.build_parser().parse_args([]).board_audit is False

    blast_server.main(["--home", str(tmp_path), "--host", "127.0.0.1", "--port", "0", "--no-embed", "--no-buddy",
                       "--no-next-guess", *(["--board-audit"] if flag else [])])

    assert events == (["start", "stop"] if flag else [])


def test_board_audit_with_a_broken_skill_stops_the_server_at_startup(tmp_path, monkeypatch):
    from blast import server as blast_server
    from blast.harness.scheduler import Scheduler

    skill = tmp_path / "pipelines" / "audit"
    skill.mkdir(parents=True)
    (skill / "pipeline.yaml").write_text("name: [unclosed\n", encoding="utf-8")
    started = []
    monkeypatch.setattr(Scheduler, "start", lambda self, *a, **k: started.append(self))

    with pytest.raises(SystemExit) as refused:
        blast_server.main(["--home", str(tmp_path), "--board-audit", "--host", "127.0.0.1", "--port", "0",
                           "--no-embed", "--no-buddy", "--no-next-guess"])

    assert refused.value.code == 2 and started == []
    assert not (tmp_path / "server.json").exists()
