import threading

import pytest

import shadow
from blast import BlastEngine
from blast.server import make_server
from fakes import FakeAPI, FakeEmbedder, bound_engine


AGENT_RUN_ENV = ("BLAST_TASK", "BLAST_AUTHOR", "BLAST_ITEM", "BLAST_PLAN_ROLES", "BLAST_STEP", "BLAST_TURN",
                 "BLAST_SESSION_ID", "CLAUDECODE")


@pytest.fixture(autouse=True)
def no_agent_run_env(monkeypatch):
    """pytest run inside an agent run (a blast implementer) inherits that run's $BLAST_* variables;
    e.g. $BLAST_PLAN_ROLES would refuse roles the test's scheduler runs. Each test starts without them
    and sets the ones it needs."""
    for name in AGENT_RUN_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def shadow_check(tmp_path):
    """The patch check of docs/design/item-state.md: after every test, each board it left under
    ``tmp_path`` is replayed with the transition table, after every record; the patches the board
    holds must be the ones the table gives."""
    yield
    found = [line for path in sorted(tmp_path.rglob("board.jsonl")) for line in shadow.check_board(path)]
    assert not found, "stored item state and the transition table disagree:\n" + "\n".join(found[:20])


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
