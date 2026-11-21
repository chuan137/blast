import threading

import pytest

import shadow
from blast import BlastEngine
from blast.core import items
from blast.server import make_server
from fakes import FakeAPI, FakeEmbedder, bound_engine

# Tests the shadow check leaves out, and why.
SHADOW_SKIPS = {f"test_approval_is_mounted_by_the_engine[{m}-gated{i}]": "mounts staged items (forms envelope)"
                for i, m in enumerate(("none", "writes", "all"))}
SHADOW_SKIPS.update({name: "mounts staged items (forms envelope)" for name in (
    "test_approve_writes_mounts_a_human_approval_item_that_holds_a_writer_until_it_says_yes",
    "test_approve_all_a_no_leaves_the_route_to_the_planner_and_a_yes_runs_the_other",
    "test_a_gated_item_whose_dependency_is_blocked_lets_the_task_go_stuck_without_a_person",
    "test_a_container_whose_branch_is_complete_is_closed_by_the_harness_with_the_returned_forms",
    "test_a_parent_resumes_once_with_the_forms_of_parallel_children_and_it_costs_no_attempt",
    "test_the_resume_waits_while_a_comment_turn_on_a_child_uses_the_parents_session",
    "test_a_task_whose_routes_all_reach_done_is_closed_resolved_by_the_idle_step",
    "test_report_fills_the_form_with_fields_and_json_and_takes_next",
    "test_report_next_overrides_and_add_creates_staged_siblings",
    "test_yield_hands_children_to_the_harness_and_ask_is_a_human_child")})
# Modules whose boards use the form envelope (staged items, parents, yields): today's derivation is
# the oracle of boards from before it and does not know them (docs/design/work-item-forms.md section 3.2).
SHADOW_SKIP_MODULES = {"test_envelope", "test_form_scenarios"}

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
    if request.node.name in SHADOW_SKIPS or request.module.__name__ in SHADOW_SKIP_MODULES:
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
