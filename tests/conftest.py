import threading
from pathlib import Path

import pytest

import shadow
from blast import BlastEngine
from blast.setup import fleet
from blast.core.items import items_of, report_schema
from blast.server import make_server
from fakes import FakeAPI, FakeEmbedder, bound_engine


AGENT_RUN_ENV = ("BLAST_PROJECT", "BLAST_TASK", "BLAST_AUTHOR", "BLAST_ITEM", "BLAST_PLAN_ROLES", "BLAST_STEP", "BLAST_TURN",
                 "BLAST_SESSION_ID", "BLAST_RUN_ID", "CLAUDECODE")


@pytest.fixture(scope="session")
def bundled_coding_fleet():
    return fleet.builtin_coding_fleet()


@pytest.fixture(scope="session")
def legacy_coding_fleet(bundled_coding_fleet):
    """The coding implementer before explicit review gates became the default."""
    from dataclasses import replace
    from blast.core.forms import Field

    fleet = bundled_coding_fleet
    impl = fleet.roles["implementer"]
    tdd = Field.from_dict({"name": "tdd", "fill": "input", "options": ["role:tester"],
                           "on_halt": "stop"}, schema_version=2)
    review = Field.from_dict({"name": "review", "default": "role:reviewer", "when": "has_diff",
                              "max_rounds": 2, "on_halt": {"redesign": "stop", "default": "resume"}},
                             schema_version=2)
    roles = {**fleet.roles, "implementer": replace(impl, form_version=2, form_fields=(*impl.form_fields, tdd, review))}
    return replace(fleet, roles=roles)


@pytest.fixture
def reuse_coding_fleet(monkeypatch, bundled_coding_fleet):
    """Reuse the installed role definitions in behavior tests with isolated project homes."""
    load = fleet.load_fleet

    def load_for_test(name=fleet.DEFAULT_FLEET, home=None, *, overlay_dirs=()):
        if name != fleet.DEFAULT_FLEET or overlay_dirs or (home and (Path(home) / fleet.FLEETS_DIR_NAME).exists()):
            return load(name, home, overlay_dirs=overlay_dirs)
        return bundled_coding_fleet

    monkeypatch.setattr(fleet, "load_fleet", load_for_test)


@pytest.fixture(autouse=True)
def no_agent_run_env(monkeypatch):
    """pytest run inside an agent run (a blast implementer) inherits that run's $BLAST_* variables;
    e.g. $BLAST_PLAN_ROLES would refuse roles the test's scheduler runs. Each test starts without them
    and sets the ones it needs."""
    for name in AGENT_RUN_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def no_real_transcripts(tmp_path_factory, monkeypatch):
    """A pipeline with an input switched on scans Claude Code's transcripts: never the developer's own."""
    from blast.extract import scan
    empty = tmp_path_factory.mktemp("no-transcripts")
    monkeypatch.setattr(scan, "transcript_root", lambda env: empty)


@pytest.fixture(autouse=True)
def fill_output_lang(request, monkeypatch):
    """The coding fleet makes every agent report repeat its ``lang`` input as ``output_lang``. Tests
    about other things do not spell it out: fill it as a compliant agent would. A test of that gate
    opts out with ``@pytest.mark.no_auto_output_lang``."""
    if request.node.get_closest_marker("no_auto_output_lang"):
        return
    real = BlastEngine.report_item

    def report_item(self, task, key, summary, **kw):
        form = dict(kw.get("form") or {})
        if "output_lang" not in form and not kw.get("declined"):
            try:
                item = items_of(self.get_blackboard_state()["tasks"][task]["entries"])[key]
                templates = self.task_templates(task, kw.get("templates"))
                schema = report_schema(item, templates, self.form_defaults()) or ()
            except (KeyError, ValueError):
                schema = ()  # the real call reports what is wrong
            fields = {f.name: f for f in schema}
            if "output_lang" in fields and item.role != "human":
                kw["form"] = {**form, "output_lang": fields["lang"].value}
        return real(self, task, key, summary, **kw)

    monkeypatch.setattr(BlastEngine, "report_item", report_item)


@pytest.fixture(autouse=True)
def unrun_agent_writes(request, monkeypatch):
    """Many tests act as an item's agent by setting only $BLAST_ITEM, with no run on the board; the
    active-run lock would refuse every such write. Let those through (no $BLAST_RUN_ID and no run at
    all on the task). Tests of the lock opt out with ``@pytest.mark.real_run_lock``."""
    if request.node.get_closest_marker("real_run_lock"):
        return
    real = BlastEngine._check_run

    def check(t, key, agent_run):
        if agent_run and not agent_run.get("run_id") and not any(
                e.get("action") == "AGENT_STARTED" for e in t["entries"]):
            return
        return real(t, key, agent_run)

    monkeypatch.setattr(BlastEngine, "_check_run", staticmethod(check))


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
