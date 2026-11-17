import threading

import pytest

import shadow
from blast import BlastEngine
from blast.core import items
from blast.server import make_server
from fakes import FakeAPI, FakeEmbedder, bound_engine

# Tests the shadow check leaves out, and why.
SHADOW_SKIPS = {}

@pytest.fixture(autouse=True)
def shadow_check(request, tmp_path, monkeypatch):
    """The shadow test of docs/design/item-state.md: after every test, each board it left under
    ``tmp_path`` (and, in test_items.py, each board it built in memory) is replayed with the stored
    item state and with today's derivation, after every record; they must agree."""
    built = {}
    if request.module.__name__ == "test_items":
        init = items._Board.__init__

        def seen(self, task, running):
            init(self, task, running)
            if isinstance(task.get("entries"), list):
                built[id(task["entries"])] = task
        monkeypatch.setattr(items._Board, "__init__", seen)
    yield
    if request.node.name in SHADOW_SKIPS:
        return
    found = [line for path in sorted(tmp_path.rglob("blackboard.jsonl")) for line in shadow.check_board(path)]
    for task in list(built.values()):  # the check itself builds more
        found += shadow.shadow(task["entries"], max_cost_usd=task.get("max_cost_usd"), run=task.get("run"))
    assert not found, "stored item state and today's derivation disagree:\n" + "\n".join(found[:20])


@pytest.fixture
def api():
    srv = FakeAPI()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def embedder():
    return FakeEmbedder()


@pytest.fixture
def engine(tmp_path, embedder):
    return bound_engine(str(tmp_path), embedder=embedder)


@pytest.fixture
def start_server(tmp_path):
    """start_server(embedder, wait=True) -> a running BlastServer on a free port, home=tmp_path.
    wait=False returns while the model may still be loading."""
    started = []

    def start(embedder, home=None, wait=True):
        srv = make_server(embedder, port=0, home=home or tmp_path)  # port 0 = any free port
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        started.append(srv)
        if wait:
            srv.model_settled.wait(5)  # model loads in the background
        return srv

    yield start
    for srv in started:
        srv.shutdown()
        srv.server_close()
