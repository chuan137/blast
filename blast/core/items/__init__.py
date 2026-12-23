"""Work items on the board: item records, state machine, routing, validation, and run context.

Design: docs/design/work-items.md and docs/design/item-state.md.
"""
# -- model: types, constants, role definitions --------------------------------
from .model import (  # noqa: F401
    ITEM, DROP, RETRY, REPORT, BLOCKED,
    DELEGATE, YIELD, HUMAN_REPLY, WAKE,
    FLOW, FLOW_LOOP,
    STAGED, OPEN, RUNNING, BLOCKED_STATE, DONE, DROPPED,
    STORED_STATES, STATE_FIELDS, ITEM_ACTIONS, _YIELDING_CAUSES,
    DIRECTOR_ROLES, HUMAN_ROLE, DEFAULT_MAX_ATTEMPTS,
    AUTO_TAG, CLOSED,
    DEFAULT_HARNESS_AUTHOR, DEFAULT_MAX_COST_USD,
    EARLIER_REPLIES,
    CODEX_MODEL, COPILOT_MODEL, PLAN_ROLES_ENV,
    ItemState, WhyKind,
    ItemRejected,
    ItemFields, _ItemFields,
    Item, ItemLimits, DEFAULT_LIMITS,
    RoleTraits, Blocked, Why,
    Entries,
    model_allowed,
)

# -- predicates: task/item query functions ------------------------------------
from .predicates import (  # noqa: F401
    _get, _as_keys, _num, _flatten_next,
    next_targets, route_targets,
    is_runnable_task, is_directed_task,
    directors_of, is_director_item, is_container,
    director_keys, director_trigger,
    is_guide_item, is_planned_item, is_sub_item,
    held, run_costs, run_cost, over_budget,
    report_origin, consecutive_auto_wakes,
    blocked_by_tasks,
)

# -- threads: board reading, replies, comment threads -------------------------
from .threads import (  # noqa: F401
    items_of, is_infra_failure, is_comment_run,
    _rfind,
    start_sources, open_reply,
    comment_responder, observed_cursor, unobserved_guides,
    comment_due, open_comment, comment_work,
)

# -- state: fold, next_state, item_changes, Replay ----------------------------
from .state import (  # noqa: F401
    fold, folded, stored_state, waits_how,
    next_state, item_changes, unpatched,
    Replay,
    _fold_into, _merge, _legacy_yielding, _settle, _diff_state, _refuse, _same,
)

# -- graph: routing, dependency graph, declarative flow queries ---------------
from .graph import (  # noqa: F401
    halts, is_halted,
    _activators, _changed_runs,
    dependants, unreachable_staged,
    flow_gates, review_cards, flow_bindings, flow_controlled, flow_members,
    diff_versions,
    dead_ends, routes_done, drained_waiting,
    waited_on, unrouted, thread_stops, blocked_delegates,
    GATE_RELEASED, GATE_ENDED,
)

# -- re-exports from runs/common/forms (items.py passed these through) --------
from ..runs import COMMENT, TURN_ENV, in_comment_turn, item_gits, pair_runs, turn_of  # noqa: F401
from ..common import AGENT_FINISHED, AGENT_STARTED, ITEM_UPDATED  # noqa: F401

from ._items_src import (  # noqa: F401
    _Board,
    board, item_state, ready, idle, why_idle,
    item_result, branch_returns, handoff_return, yield_return,
    ItemState as _ItemState_check,  # already exported from model, just verify
    item_schema, report_schema, bind_form,
    with_form_defaults, approval_values,
    project_output, project_forms,
    step_gits,
    _spec, _safe_schema, _Board,
)
